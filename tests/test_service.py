from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tinvest_cli import custom
from tinvest_cli.cache import InstrumentCache
from tinvest_cli.errors import AmbiguousInstrument, CliError, InstrumentNotFound
from tinvest_cli.models import Account, Instrument
from tinvest_cli.service import TinkoffService, paid, sort_rows
from tinvest_cli.values import parse_ts, quantize

from . import data

UTC = timezone.utc
BROKER, IIS = "4011111111", "4022222222"


def test_what_was_paid_is_known_for_this_very_listing(service):
    held = service.portfolio(service.select_account(BROKER))
    assert paid(held, service.resolve("LKOH")) == Decimal("7120.50")
    assert paid(held, service.resolve("TMON_TQTF")) == Decimal("10.05")
    assert paid(held, service.resolve("TMON_TQBR")) is None  # the same fund on another board: another listing
    assert paid(held, service.resolve("GAZP")) is None  # and this one is not held at all


def test_the_default_choice_names_one_of_the_sources(service, tmp_path, monkeypatch):
    monkeypatch.setenv("TINVEST_CONFIG_DIR", str(tmp_path / "config"))  # not the portfolios of this machine
    assert service.default_source() is None  # nothing chosen: the screen opens on everything together
    service.default_account = "2"
    chosen = service.default_source()
    assert chosen.key == IIS and chosen.account is not None and chosen.label == "ИИС"
    for gone in ("4033333333", "all", "no-such-thing"):  # a closed account is no source; the rest is no choice
        service.default_account = gone
        assert service.default_source() is None, gone
    custom.save(custom.parse("gold", {"positions": [{"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"}]}))
    service.default_account = "gold"
    chosen = service.default_source()
    assert chosen.key == "gold" and chosen.own is not None and chosen.label == "Свой портфель · gold"
    titled = custom.parse("gold", {"title": "ИИС *1234", "positions": [{"symbol": "GLDRUB_TOM", "qty": "1"}]})
    custom.save(titled)
    assert service.default_source().label == "ИИС *1234 · gold"  # the title, as an account's name would
    assert service.sources()[0][-1].label == "ИИС *1234 · gold"
    portfolio = service.custom_portfolio(titled)
    assert portfolio.account.title == "ИИС *1234" and portfolio.account.id == "gold"
    assert portfolio.to_dict()["account"] == {"id": "gold", "name": "ИИС *1234", "type": "custom"}


def test_accounts_are_parsed_and_requested_once(service, fake):
    accounts = service.accounts()
    assert [account.id for account in accounts] == [BROKER, IIS, "4033333333"]
    assert accounts[0].type_label == "Брокерский" and accounts[0].opened_date is not None
    assert accounts[1].type_label == "ИИС" and accounts[1].access_label == "чтение"
    assert not accounts[2].usable and accounts[2].status_label == "закрыт"
    service.accounts()
    assert len(fake.calls) == 1


def test_account_types_the_live_api_reports():
    box = Account.from_api(data.INVEST_BOX)
    assert box.type_label == "Инвесткопилка" and box.usable and box.access_label == "чтение"
    assert Account.from_api({**data.ACCOUNTS[2]}).type_label == "Брокерский"


def test_select_account(service):
    assert service.select_account(BROKER).id == BROKER
    assert service.select_account("2").id == IIS
    with pytest.raises(CliError, match="не найден"):
        service.select_account("9")
    with pytest.raises(CliError) as info:
        service.select_account()
    assert "Несколько счетов" in info.value.message and "ti use" in info.value.hint


def test_single_usable_account_is_picked_automatically(service, fake):
    fake.accounts = data.ACCOUNTS[1:]
    assert service.select_account().id == IIS  # the closed account does not count
    fake.accounts = [data.ACCOUNTS[2]]
    with pytest.raises(CliError, match="Нет счетов"):
        TinkoffService(service.client).select_account()  # a fresh service: accounts are cached per invocation


def test_default_account_comes_from_settings(service):
    service.default_account = IIS
    assert service.select_account().id == IIS
    assert service.select_account("1").id == BROKER  # an explicit choice wins


def test_resolve_by_figi_ticker_class_and_ticker(service):
    assert service.resolve(data.SBER["figi"]).uid == data.SBER["uid"]
    assert service.resolve(data.LKOH["uid"]).uid == data.LKOH["uid"]
    assert service.resolve("sber_tqbr").uid == data.SBER["uid"]
    assert service.resolve("SBERP").ticker == "SBERP"
    assert service.resolve("SBER").uid == data.SBER["uid"]  # the exact ticker beats the SBERP prefix match


def test_ticker_with_class_goes_to_the_api_the_way_it_wants(service, fake):
    """The live API takes the bare ticker in ``id`` and the board in ``classCode``; anything else is "not found"."""
    assert service.resolve("SBER_SMAL").class_code == "SMAL"
    body = next(body for method, body, _ in fake.calls if method == "GetInstrumentBy")
    assert body == {"id": "SBER", "idType": "INSTRUMENT_ID_TYPE_TICKER", "classCode": "SMAL"}


def test_bare_ticker_takes_the_main_board_and_reads_its_full_card(service, fake):
    """One ticker sits on several boards: the main one is shown.

    Search results carry no currency, so the chosen instrument's full card is read by its uid.
    """
    found = service.resolve("SBER")
    assert found.class_code == "TQBR" and found.currency == "RUB"
    lookups = [body for method, body, _ in fake.calls if method == "GetInstrumentBy"]
    assert lookups == [{"id": data.SBER["uid"], "idType": "INSTRUMENT_ID_TYPE_UID"}]


def test_one_paper_on_several_boards_is_never_a_question(service):
    """The main board is shown (TQBR for shares and funds alike); a second exchange is just another board.

    The live API's "open for trading" flag changes with the day of the week, so it must not decide:
    on a day off the main board looks closed while a side one does not.
    """
    assert service.resolve("GAZP").class_code == "TQBR"  # even though the SPB listing is tradable too
    assert service.resolve("GAZP_SPBXM").class_code == "SPBXM"
    assert service.resolve("TMON").class_code == "TQBR"
    assert service.resolve("TMON_TQTF").class_code == "TQTF"
    assert [(item.ticker, item.class_code) for item in service.search("TMON")] == [
        ("TMON", "TQBR"),
        ("TMON", "TQTF"),
    ]


def test_ticker_with_class_is_cached_under_that_name(client, tmp_path, fake):
    path = tmp_path / "cache.json"
    service = TinkoffService(client, InstrumentCache(path))
    assert service.resolve("sber_tqbr").uid == data.SBER["uid"]
    service.cache.flush()
    assert InstrumentCache(path).get("SBER_TQBR").uid == data.SBER["uid"]


def test_resolve_reports_ambiguity(service):
    with pytest.raises(AmbiguousInstrument) as info:
        service.resolve("DUAL")  # a share and a bond of the same name answer equally well
    assert {item.class_code for item in info.value.candidates} == {"TQBR", "TQCB"}
    assert service.resolve("DUAL_TQCB").uid == data.DUAL_BOND["uid"]


def test_resolve_unknown(service):
    for query in ("NOPE", "BBG00ZZZZZZ9"):
        with pytest.raises(InstrumentNotFound):
            service.resolve(query)


def test_search_ranks_exact_ticker_and_main_board_first(service):
    found = service.search("SBER")
    assert [(item.ticker, item.class_code) for item in found] == [
        ("SBER", "TQBR"),
        ("SBER", "SMAL"),
        ("SBER", "SPEQ"),
        ("SBERP", "TQBR"),
    ]


def test_search_prefers_a_name_that_starts_with_the_query(service, fake):
    fake.instruments = [
        dict(item, name="НФК-Сбережения") if item is data.SBER_PREF else item for item in data.INSTRUMENTS
    ]
    found = service.search("сбер")
    assert found[0].ticker == "SBER" and found[-1].ticker == "SBERP"
    assert service.resolve("сбер").class_code == "TQBR"


def test_search_name_fragment_with_single_hit_resolves(service, fake):
    fake.instruments = [dict(item, name="Уникальное имя") if item is data.ETF else item for item in data.INSTRUMENTS]
    assert service.resolve("уникальное").uid == data.ETF["uid"]


@pytest.fixture
def portfolio(service, fake) -> object:
    return service.portfolio(service.select_account(BROKER))


def test_one_rate_per_currency_and_the_brokers_own_price_wins(service, fake):
    positions = [dict(item) for item in data.POSITIONS]
    for item in positions:
        if item["figi"] == "USD000UTSTOM":
            item["currentPrice"] = data.money("79", "RUB")  # the price the broker shows for the dollars on the account
    fake.portfolios[BROKER] = {**fake.portfolios[BROKER], "positions": positions}
    portfolio = service.portfolio(service.select_account(BROKER))
    usd = next(row for row in portfolio.cash if row.currency == "USD")
    aapl = next(row for row in portfolio.securities if row.ticker == "AAPL")
    assert usd.value_pf == Decimal(1020) * 79
    assert aapl.value_pf == Decimal("3466.5") * 79  # the very rate the broker's own totals are built on

    fake.portfolios[BROKER]["positions"] = [item for item in positions if item["figi"] != "USD000UTSTOM"]
    portfolio = service.portfolio(service.select_account(BROKER))
    aapl = next(row for row in portfolio.securities if row.ticker == "AAPL")
    assert aapl.value_pf == Decimal("279053.25")  # no dollars on the account: the last deal of the USD/RUB pair


def test_a_security_in_a_currency_without_a_rate_is_left_unknown(service, fake):
    """A euro bond after the euro pair is gone, with no euro cash on the account to reveal the broker's rate."""
    fake.instruments = [*data.INSTRUMENTS, data.EUR_BOND]
    fake.portfolios[IIS] = {
        **fake.portfolios[IIS],
        "positions": [*fake.portfolios[IIS]["positions"], data.position(data.EUR_BOND, "10", "100", "101", "10")],
    }
    portfolio = service.portfolio(service.select_account(IIS))
    bond = next(row for row in portfolio.securities if row.ticker == data.EUR_BOND["ticker"])
    assert bond.currency == "EUR" and bond.value == Decimal(1010)
    assert bond.value_pf is None and bond.weight is None  # unknown rather than wrong
    assert portfolio.missing_rates == {"EUR"}
    assert portfolio.to_dict()["missing_fx_rates"] == ["EUR"]


def test_blocked_lots_are_reported_in_pieces(service, fake):
    """The API counts blocked lots; the lot size comes from the instrument card."""
    gazp = data.position(data.GAZP_TQBR, "100", "250", "260", "1000", blocked_lots="2")
    fake.portfolios[BROKER] = {**fake.portfolios[BROKER], "positions": [*data.POSITIONS, gazp]}
    row = next(row for row in service.portfolio(service.select_account(BROKER)).securities if row.ticker == "GAZP")
    assert row.blocked == 20 and row.blocked_lots == 2

    fake.instruments = [item for item in data.INSTRUMENTS if item is not data.GAZP_TQBR]
    service.cache = InstrumentCache(None)  # forget the card read a moment ago
    row = next(row for row in service.portfolio(service.select_account(BROKER)).securities if row.ticker == "GAZP")
    assert row.blocked is None and row.blocked_lots == 2  # no card, no lot size: the lots are reported as they are


def test_portfolio_joins_instruments_and_fx(portfolio, fake):
    assert portfolio.currency == "RUB"
    assert portfolio.total == data.TOTAL and portfolio.expected_yield == data.EXPECTED_YIELD
    assert len(portfolio.rows) == 9 and len(portfolio.securities) == 5
    assert len(portfolio.cash) == 4 and len(portfolio.virtual_rows) == 1

    rows = {row.ticker: row for row in portfolio.securities}
    sber = rows["SBER"]
    assert sber.kind == "share" and sber.qty == 150 and sber.value == Decimal("45180.00")
    assert sber.value_pf == Decimal("45180.00") and sber.pnl == Decimal(6420)
    assert sber.pnl_pct == quantize(Decimal("42.80") / Decimal("258.40") * 100, 4)
    assert sber.weight == quantize(Decimal("45180") / data.TOTAL * 100, 4)
    assert sber.blocked == 10 and sber.name == "Сбербанк"

    aapl = rows["AAPL"]
    assert aapl.currency == "USD" and aapl.value == Decimal("3466.50")
    assert aapl.value_pf == Decimal("279053.25")  # at the last USD/RUB deal
    assert aapl.pnl == Decimal("58805.25")  # the broker's figure, already in rubles

    usd = next(row for row in portfolio.cash if row.currency == "USD")
    assert usd.value == Decimal(1020) and usd.value_pf == Decimal("82110.00") and usd.pnl_pct is None
    kzt = next(row for row in portfolio.cash if row.currency == "KZT")
    assert kzt.value_pf == Decimal("800.00")  # the broker's price of the tenge on the account
    assert portfolio.missing_rates == set()
    # cash needs no instrument card: its FIGI already names the currency
    looked_up = {body["id"] for method, body, _ in fake.calls if method == "GetInstrumentBy"}
    assert looked_up == {data.SBER["uid"], data.LKOH["uid"], data.AAPL["uid"], data.BOND["uid"], data.ETF["uid"]}

    assert portfolio.virtual_rows[0].ticker == "LKOH" and portfolio.virtual_rows[0].expires is not None


def test_portfolio_totals_and_unrealized_return(portfolio):
    assert portfolio.class_total("share") == Decimal("394033.25")
    assert portfolio.securities_cost == Decimal("345200.50")  # 535 905.42 − 126 790.67 cash − 63 914.25 profit
    assert portfolio.pnl_pct == quantize(data.EXPECTED_YIELD / Decimal("345200.50") * 100, 4)


def test_portfolio_json_keeps_exact_decimals(portfolio):
    payload = portfolio.to_dict()
    assert payload["total_amount"] == "535905.42" and payload["expected_yield"] == "63914.25"
    assert payload["missing_fx_rates"] == [] and len(payload["virtual_positions"]) == 1
    aapl = next(item for item in payload["positions"] if item["ticker"] == "AAPL")
    assert aapl["value"] == "3466.5" and aapl["value_portfolio_currency"] == "279053.25"
    assert aapl["expected_yield"] == "58805.25" and aapl["currency"] == "USD"
    sber = next(item for item in payload["positions"] if item["ticker"] == "SBER")
    assert sber["blocked"] == "10"


def test_fx_uses_tradeable_pair_and_pivot_currency(service, fake):
    rates, missing = service.fx_rates({"USD", "CNY", "RUB"}, "RUB")
    assert rates == {"RUB": Decimal(1), "USD": data.USD_RATE, "CNY": Decimal("11.2")}  # USD000UTSTOM, CNYRUB_TOM
    assert not missing
    requested = next(body["instrumentId"] for method, body, _ in fake.calls if method == "GetLastPrices")
    assert data.USD_PAIR["uid"] in requested  # the tradeable pair first, the closed twin only as a fallback
    assert len(fake.calls) == 2  # the currency list is loaded once

    rates, missing = service.fx_rates({"RUB", "USD", "CNY"}, "USD")
    assert not missing
    assert rates["USD"] == 1 and rates["RUB"] == Decimal(1) / data.USD_RATE
    assert rates["CNY"] == Decimal("11.2") / data.USD_RATE

    # the broker's own price of the euro on the account stands in for the euro pair that no longer exists
    rates, missing = service.fx_rates({"EUR"}, "RUB", known={"EUR": data.EUR_RATE})
    assert rates == {"RUB": Decimal(1), "EUR": data.EUR_RATE} and not missing


def test_fx_ignores_stale_and_missing_pair_prices(service, fake):
    rates, missing = service.fx_rates({"USD", "TJS", "KZT", "EUR"}, "RUB")
    assert set(rates) == {"RUB", "USD"}
    assert missing == {"TJS", "KZT", "EUR"}  # the somoni pair last traded long ago; tenge and euro have no pair


def test_fx_without_foreign_currencies_makes_no_requests(service, fake):
    assert service.fx_rates({"RUB"}, "RUB") == ({"RUB": Decimal(1)}, set())
    assert fake.calls == []


def test_portfolio_in_requested_currency(service, fake):
    portfolio = service.portfolio(service.select_account(IIS), "USD")
    assert fake.calls[1][:2] == ("GetPortfolio", {"accountId": IIS, "currency": "USD"})
    assert portfolio.currency == "USD" and portfolio.total == Decimal(6200)  # named by the response itself
    sber = portfolio.securities[0]
    assert sber.currency == "RUB" and sber.value == Decimal(5200)  # the instrument keeps its ruble price
    dollars = Decimal(5200) / data.USD_RATE  # the ruble itself is converted through the dollar pair
    assert abs(sber.value_pf - dollars) < Decimal("1e-18")


def test_one_failed_instrument_does_not_hide_the_portfolio(service, fake):
    original = fake.handle

    def flaky(method, body, auth):
        if method == "GetInstrumentBy" and body.get("id") == data.AAPL["uid"]:
            return 500, {"code": 13, "message": "internal"}
        return original(method, body, auth)

    fake.handle = flaky
    portfolio = service.portfolio(service.select_account(BROKER))
    aapl = next(row for row in portfolio.securities if row.figi == data.AAPL["figi"])
    assert (
        aapl.ticker == "AAPL" and aapl.name == "" and aapl.value == Decimal("3466.5")
    )  # the position names its ticker
    assert aapl.currency == "USD" and aapl.value_pf == Decimal("279053.25")  # its price says the currency
    assert {row.ticker for row in portfolio.securities} == {"SBER", "LKOH", "SU26207RMFS4", "TMON", "AAPL"}
    assert portfolio.failed_instruments == 1  # after the client's own retries gave up


def test_instrument_cache_prevents_refetching(client, tmp_path, fake):
    path = tmp_path / "cache" / "instruments.json"
    lookups = lambda: len([1 for method, _, _ in fake.calls if method == "GetInstrumentBy"])  # noqa: E731
    first = TinkoffService(client, InstrumentCache(path))
    first.portfolio(first.select_account(BROKER))
    assert lookups() == 5  # SBER, LKOH, AAPL, bond, fund; the virtual LKOH reuses the same metadata
    assert path.exists()

    second = TinkoffService(client, InstrumentCache(path))
    second.portfolio(second.select_account(BROKER))
    assert lookups() == 5

    uncached = TinkoffService(client)
    uncached.portfolio(uncached.select_account(BROKER))
    assert lookups() == 10


def test_cache_survives_roundtrip_expiry_and_damage(tmp_path):
    path = tmp_path / "cache.json"
    cache = InstrumentCache(path)
    cache.put(Instrument.from_api(data.SBER))
    cache.flush()

    fresh = InstrumentCache(path)
    assert fresh.get(data.SBER["figi"]).ticker == "SBER"
    restored = fresh.get(data.SBER["uid"])
    assert restored.name == "Сбербанк" and restored.first_candle == datetime(2015, 1, 5, 7, tzinfo=UTC)
    assert InstrumentCache(path, ttl_seconds=-1).get(data.SBER["figi"]) is None

    path.write_text("{not json", encoding="utf-8")
    assert InstrumentCache(path).get(data.SBER["figi"]) is None
    assert InstrumentCache(None).get("anything") is None  # caching switched off


def test_sort_rows_puts_unknown_last(portfolio):
    rows = [replace(row) for row in portfolio.rows]
    by_value = sort_rows(rows, "value")
    assert by_value[0].ticker == "AAPL"  # 279 053.25 ₽ is the largest position
    assert by_value[-1].currency == "KZT"  # 800 ₽ is the smallest one
    tenge = next(row for row in rows if row.currency == "KZT")
    tenge.value_pf = tenge.weight = None
    assert sort_rows(rows, "value")[-1] is tenge  # an unknown value cannot take part in the sorting
    assert sort_rows(rows, "weight")[-1] is tenge
    assert sort_rows(rows, "ticker")[0].ticker == "AAPL"  # text goes A→Z by default
    assert [row.kind for row in sort_rows(rows, "pnl_pct")[-4:]] == ["currency"] * 4  # money has no return: last
    assert [row.ticker for row in sort_rows(portfolio.securities, "ticker")] == [
        "AAPL",
        "LKOH",
        "SBER",
        "SU26207RMFS4",
        "TMON",
    ]
    assert sort_rows(portfolio.securities, "pnl")[0].ticker == "AAPL"  # numbers go biggest-first
    assert sort_rows(portfolio.securities, "pnl")[-1].ticker == "LKOH"
    assert sort_rows(portfolio.securities, "pnl", ascending=True)[0].ticker == "LKOH"
    with pytest.raises(CliError):
        sort_rows(rows, "colour")


def test_candles_are_sorted_and_parsed(service):
    first = parse_ts(data.make_candles()[0]["time"])
    candles = service.candles(data.SBER["figi"], first, first + timedelta(days=30), "1d")
    assert 15 <= len(candles) <= 25 and candles == sorted(candles, key=lambda candle: candle.time)
    assert all(
        candle.high >= max(candle.open, candle.close) >= min(candle.open, candle.close) >= candle.low
        for candle in candles
    )
    assert all(candle.complete and candle.low > 0 for candle in candles)


def test_intraday_candles_fill_the_session_and_split_the_day(service):
    first = parse_ts(data.make_candles()[0]["time"])  # a Monday
    days = service.candles(data.SBER["figi"], first, first + timedelta(days=5), "1d")
    bars = service.candles(data.SBER["figi"], first, first + timedelta(days=5), "1h")
    assert len(days) == 5 and len(bars) == 5 * 9  # 07:00–15:40 UTC, nine hourly bars
    assert all(7 <= bar.time.hour <= 15 for bar in bars)
    by_day = {}
    for bar in bars:
        by_day.setdefault(bar.time.date(), []).append(bar)
    for day, session in by_day.items():
        assert session[0].open == next(candle.open for candle in days if candle.time.date() == day)
        assert session[-1].close == next(candle.close for candle in days if candle.time.date() == day)


def test_the_move_of_a_day_is_measured_against_the_session_before_the_last(service, fake):
    fake.candles = data.daily_candles("290", "295", "301.20")  # the last session is the one the price is from
    (quote,) = service.quotes([service.resolve("SBER")])
    assert (quote.price, quote.previous_close, quote.time) == (
        Decimal("301.2"),
        Decimal("295"),
        parse_ts(data.LAST_PRICES[0]["time"]),
    )
    assert (quote.change, quote.change_pct) == (Decimal("6.2"), Decimal("2.1017"))
    fake.candles = data.daily_candles("295")  # one session before the price's own is not enough: nothing to measure
    quote = service.quotes([service.resolve("SBER")])[0]
    assert quote.price == Decimal("301.2") and quote.previous_close is None and quote.change_pct is None


def test_a_board_without_candles_keeps_its_price(service, fake, monkeypatch):
    handle = fake.handle

    def broken(method, body, auth):
        if method == "GetCandles":
            return 500, {"code": 9, "message": "internal error", "description": "50001"}
        return handle(method, body, auth)

    monkeypatch.setattr(fake, "handle", broken)
    (quote,) = service.quotes([service.resolve("SBER")])
    assert quote.price == Decimal("301.2") and quote.previous_close is None and quote.change is None


def test_a_bonds_chart_says_how_much_one_of_its_units_is(service, fake):
    bond = service.chart(service.resolve("SU26207RMFS4"), period=timedelta(days=10))
    assert bond.unit == Decimal(10)  # its candles are in percent of a nominal of 1 000 ₽
    assert service.chart(service.resolve("SBER"), period=timedelta(days=10)).unit is None  # a share's are in money
