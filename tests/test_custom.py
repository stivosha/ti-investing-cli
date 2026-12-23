"""The user's own portfolios: the specs typed on the command line, the file, the valuation, the commands."""

import io
import json
import re
from decimal import Decimal

import pytest

from tinvest_cli import cli, custom
from tinvest_cli.custom import parse_cash, parse_purchase, withdraw
from tinvest_cli.errors import CliError, InstrumentNotFound
from tinvest_cli.models import Instrument, cash_code, is_metal, shown_kind
from tinvest_cli.values import quantize

from . import data

IIS = "4022222222"
NBSP, RUB = "\u00a0", "\u00a0₽"
GOLD_PRICE = Decimal("10001.50")  # the last deal of the gold pair, as in the fixtures
GOLD_VALUE = GOLD_PRICE * 2  # two grams
GOLD_PROFIT = (GOLD_PRICE - 9721) * 2  # bought at 9736 and 9706
GOLD_RETURN = quantize((GOLD_PRICE / 9721 - 1) * 100, 4)
GOLD_PURCHASES = [
    {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"},
    {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9706"},
]


def own(name: str, cash: dict, *positions: dict) -> object:
    """A portfolio definition as if read from a file."""
    return custom.parse(name, {"cash": cash, "positions": list(positions)})


# ---- what the user types --------------------------------------------------------------------------


def test_position_specs():
    one, two = parse_purchase("GLDRUB_TOM@9736,9706")  # one piece at each price
    assert one.symbol == "GLDRUB_TOM" and (one.qty, one.price, two.price) == (1, Decimal(9736), Decimal(9706))
    (average,) = parse_purchase("SBER:10@250.50")
    assert (average.qty, average.price, average.in_lots) == (10, Decimal("250.50"), False)
    first, second = parse_purchase("LKOH:8@6000,7000")  # as many pieces as there are prices
    assert first.qty == second.qty == 4 and first.price == Decimal(6000)
    (free,) = parse_purchase("sber:10")  # no purchase price: only the value will be shown
    assert free.symbol == "sber" and free.qty == 10 and free.price is None
    (grams,) = parse_purchase(
        "GLDRUB_TOM:13.70@9734.28"
    )  # a fractional quantity at one price: there is nothing to split
    assert grams.qty == Decimal("13.70") and grams.price == Decimal("9734.28")
    first_grams, second_grams = parse_purchase("GLDRUB_TOM:13.5@9736,9706")  # 6.75 g at each of two prices
    assert first_grams.qty == second_grams.qty == Decimal("6.75")
    for text in ("TMON:5л@10.05", "tmon:5LOT@10.05", "TMON:5l@10.05"):  # counted in lots
        (lots,) = parse_purchase(text)
        assert lots.qty == 5 and lots.in_lots and lots.price == Decimal("10.05"), text


@pytest.mark.parametrize(
    "text",
    [
        "SBER",
        "SBER:",
        "SBER:@5",
        "SBER:10@",
        "SBER:10@5,",
        "SBER:10@x",
        "SBER:-1@5",
        "SBER:0@5",
        "SBER:7@10,20,30",
        "SBER:3@10,20",  # three pieces do not split evenly over two prices
        "GLDRUB_TOM:13.7@9736,9706,9711",  # nor do 13.7 grams over three prices, though a fraction may split at all
        "10 SBER",
    ],
)
def test_position_specs_that_cannot_be_understood(text):
    with pytest.raises(CliError):
        parse_purchase(text)


def test_cash_specs():
    assert parse_cash("RUB=421.91") == ("RUB", Decimal("421.91"))
    assert parse_cash(" usd =100") == ("USD", Decimal(100))
    assert parse_cash("EUR=10,5") == ("EUR", Decimal("10.5"))
    for text in ("RUB", "RUB=", "RUB=0", "RUB=-5", "RUB=x", "RUB=421.91,00", "EUROS=1"):
        with pytest.raises(CliError):
            parse_cash(text)


def test_portfolio_names():
    assert custom.check_name(" Gold ") == "gold"
    assert custom.check_name("model_2026.v2") == "model_2026.v2"
    for name in ("", "12", "my gold", "../x", "a/b", ".hidden", "x" * 41, "сбербанк"):
        with pytest.raises(CliError):
            custom.check_name(name)


# ---- the file -------------------------------------------------------------------------------------


def test_the_file_is_read_and_written_back_the_same(tmp_path):
    path = tmp_path / "mine.json"
    source = {
        "title": " ИИС *1234 ",
        "note": " Золото в другом банке ",
        "cash": {"RUB": "421.91", "usd": 100},
        "positions": [
            {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"},
            {"symbol": "TMON", "lots": 5, "price": 10.05},  # numbers are accepted too, without losing kopecks
            {"symbol": "SBER", "qty": 10},
            {"symbol": "SBER", "qty": "3", "price": 0},  # a gift: no cost, and still a position
        ],
    }
    path.write_text(json.dumps(source), encoding="utf-8")
    mine = custom.parse("mine", json.loads(path.read_text(encoding="utf-8")), path)
    assert mine.name == "mine" and mine.path == path and mine.note == "Золото в другом банке"
    assert mine.title == "ИИС *1234" and mine.heading == "ИИС *1234"  # what it is called; the spaces are gone
    assert mine.cash == {"RUB": Decimal("421.91"), "USD": Decimal(100)}
    assert [(item.qty, item.price, item.in_lots) for item in mine.purchases] == [
        (1, Decimal(9736), False),
        (5, Decimal("10.05"), True),
        (10, None, False),
        (3, Decimal(0), False),
    ]
    assert mine.to_dict() == {
        "title": "ИИС *1234",
        "note": "Золото в другом банке",
        "cash": {"RUB": "421.91", "USD": "100"},
        "positions": [
            {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"},
            {"symbol": "TMON", "lots": "5", "price": "10.05"},
            {"symbol": "SBER", "qty": "10"},
            {"symbol": "SBER", "qty": "3", "price": "0"},
        ],
    }


@pytest.mark.parametrize(
    ("payload", "words"),
    [
        ([], "JSON-объект"),
        ({"cash": {}, "extra": 1}, "неизвестное поле «extra»"),
        ({"title": 5}, "«title»"),
        ({"title": "я" * 41}, "«title» — одна строка"),
        ({"title": "ИИС\n*1234"}, "«title» — одна строка"),
        ({"note": 5}, "«note»"),
        ({"cash": []}, "«cash»"),
        ({"cash": {"RUB": "много"}}, "не число"),
        ({"cash": {"RUB": "-5"}}, "больше нуля"),
        ({"cash": {"EURO": "1"}}, "код валюты"),
        ({"positions": {}}, "«positions»"),
        (
            {"positions": [{"symbol": "SBER", "qty": "1", "price": "2", "cost": 3}]},
            "позиция 1: неизвестное поле «cost»",
        ),
        ({"positions": [{"symbol": "SBER", "qty": "1"}, {"qty": "1"}]}, "позиция 2: не заполнено «symbol»"),
        ({"positions": [{"symbol": "SBER", "qty": "1", "lots": "1"}]}, "нужно одно из двух"),
        ({"positions": [{"symbol": "SBER"}]}, "нужно одно из двух"),
        ({"positions": [{"symbol": "SBER", "qty": "0"}]}, "больше нуля"),
        ({"positions": [{"symbol": "SBER", "qty": "1", "price": "-2"}]}, "больше нуля"),
    ],
)
def test_a_damaged_file_names_the_place(payload, words):
    with pytest.raises(CliError) as info:
        custom.parse("mine", payload)
    assert words in info.value.message


@pytest.fixture
def directory(tmp_path, monkeypatch) -> object:
    monkeypatch.setenv("TINVEST_CONFIG_DIR", str(tmp_path / "config"))
    return custom.portfolios_dir()


def test_portfolios_are_saved_found_listed_and_deleted(directory):
    assert custom.find("gold") is None
    assert custom.scan() == ([], [])
    mine = custom.parse("Gold", {"cash": {"RUB": "1"}, "positions": [{"symbol": "SBER", "qty": 2}]})
    path = custom.save(mine)
    assert path == directory / "gold.json" and mine.path == path
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {"cash": {"RUB": "1"}, "positions": [{"symbol": "SBER", "qty": "2"}]}
    found = custom.find(" GOLD ")  # the name is a file name: lower-case, whatever was typed
    assert found is not None and found.name == "gold" and found.cash == {"RUB": Decimal(1)}
    assert found.title == "" and found.heading == "Свой портфель"  # nothing was typed for a title
    for selector in (None, "", "2", "4011111111", "no such!", "sber"):  # accounts, or not a name at all
        assert custom.find(selector) is None
    assert [spec.name for spec in custom.scan()[0]] == ["gold"]
    assert custom.delete("gold") == path and not path.exists()
    with pytest.raises(CliError, match="не найден"):
        custom.delete("gold")
    with pytest.raises(CliError, match="не найден"):
        custom.load("gold")


def test_a_damaged_file_is_reported_not_hidden(directory):
    directory.mkdir(parents=True)
    (directory / "broken.json").write_text("{not json", encoding="utf-8")
    (directory / "Bad Name.json").write_text("{}", encoding="utf-8")
    (directory / "notes.txt").write_text("", encoding="utf-8")  # not a portfolio
    found, broken = custom.scan()
    assert found == []
    assert [name for name, _ in broken] == ["Bad Name.json", "broken.json"]
    with pytest.raises(CliError) as info:
        custom.load("broken")
    assert str(directory / "broken.json") in info.value.message
    assert "Исправьте файл" in info.value.hint


def test_withdraw_takes_the_oldest_purchase_first():
    mine = custom.parse(
        "mine",
        {
            "cash": {"RUB": "100", "USD": "50"},
            "positions": [
                {"symbol": "SBER_TQBR", "qty": "10", "price": "250"},
                {"symbol": "SBER_TQBR", "qty": "5", "price": "260"},
                {"symbol": "LKOH", "qty": "1"},
            ],
        },
    )
    withdraw(mine, "sber", Decimal(12))  # ten at 250 and two at 260 go
    assert [(item.qty, item.price) for item in mine.purchases] == [(3, Decimal(260)), (1, None)]
    withdraw(mine, "SBER_TQBR")  # the rest of it
    assert [item.symbol for item in mine.purchases] == ["LKOH"]
    withdraw(mine, "RUB", Decimal(30))
    assert mine.cash == {"RUB": Decimal(70), "USD": Decimal(50)}
    withdraw(mine, "usd")
    assert mine.cash == {"RUB": Decimal(70)}
    withdraw(mine, "LKOH")
    assert mine.purchases == ()
    with pytest.raises(CliError, match="нет «GAZP»"):
        withdraw(mine, "GAZP")

    short = custom.parse("short", {"positions": [{"symbol": "SBER", "qty": "3"}], "cash": {"RUB": "5"}})
    for target, qty in (("SBER", Decimal(4)), ("RUB", Decimal(6))):
        with pytest.raises(CliError, match="а убрать просят"):
            withdraw(short, target, qty)
    assert len(short.purchases) == 1 and short.cash == {"RUB": Decimal(5)}  # nothing was taken

    both = custom.parse(
        "both", {"positions": [{"symbol": "TMON_TQBR", "qty": "1"}, {"symbol": "TMON_TQTF", "qty": "2"}]}
    )
    with pytest.raises(CliError, match="нескольким"):  # the bare ticker names two boards here
        withdraw(both, "TMON")
    withdraw(both, "TMON_TQTF")
    assert [item.symbol for item in both.purchases] == ["TMON_TQBR"]


# ---- kinds ----------------------------------------------------------------------------------------


def test_a_metal_is_told_apart_from_money():
    assert cash_code("USD000UTSTOM", "KZTRUB_TOM") == "USD"
    assert cash_code("KZTRUB_TOM") == "KZT"
    assert cash_code("GLDRUB_TOM") == "GLD"  # the pair's shape says "a currency", and it is gold
    assert cash_code("BBG000VJ5YR4") == ""
    gold, dollar = Instrument.from_api(data.GOLD), Instrument.from_api(data.USD_PAIR)
    assert gold.kind == dollar.kind == "currency"  # that is how the API sees both
    assert shown_kind(gold) == "metal"
    assert shown_kind(dollar) == "currency"
    assert is_metal(data.metal(data.GOLD, "1", "1", "1", "0"))
    assert not is_metal({"instrumentType": "currency", "ticker": "USD000UTSTOM", "figi": "BBG0013HGFT4"})
    assert not is_metal(data.position(data.SBER, "1", "1", "1", "0"))


# ---- valuation ------------------------------------------------------------------------------------


def test_own_portfolio_is_valued_at_the_last_deal(service, fake):
    """The first portfolio asked for: 421.91 rubles and two grams of gold bought at 9736 and 9706."""
    portfolio = service.custom_portfolio(own("gold", {"RUB": "421.91"}, *GOLD_PURCHASES))
    (gold,) = portfolio.securities
    (money,) = portfolio.cash
    assert gold.kind == "metal" and gold.name == "Золото" and gold.currency == "RUB"
    assert gold.qty == 2 and gold.avg_price == 9721 and gold.price == GOLD_PRICE
    assert gold.value == GOLD_VALUE and gold.pnl == GOLD_PROFIT and gold.pnl_pct == GOLD_RETURN
    assert money.currency == "RUB" and money.qty == Decimal("421.91") and money.value_pf == Decimal("421.91")
    total = GOLD_VALUE + Decimal("421.91")
    assert portfolio.currency == "RUB" and portfolio.total == total and portfolio.expected_yield == GOLD_PROFIT
    assert (
        portfolio.account.id == "gold"
        and portfolio.account.type == "custom"
        and portfolio.account.title == "Свой портфель"
    )
    assert portfolio.securities_cost == Decimal(19442) and portfolio.pnl_pct == GOLD_RETURN
    assert portfolio.totals == {"metal": GOLD_VALUE, "currency": Decimal("421.91")}
    assert gold.weight == quantize(GOLD_VALUE / total * 100, 4)
    assert money.weight == quantize(Decimal("421.91") / total * 100, 4)
    assert portfolio.missing_rates == set() and portfolio.unpriced == [] and portfolio.unset_cost == 0
    methods = fake.methods()
    assert "GetPortfolio" not in methods and "GetAccounts" not in methods  # the broker is not asked about the account
    assert "BondBy" not in methods and "Currencies" not in methods  # a ruble metal needs neither bond terms nor rates


def test_own_portfolio_converts_and_keeps_boards_and_lots_apart(service):
    mine = own(
        "mix",
        {"USD": "100"},
        {"symbol": "AAPL", "qty": "10", "price": "180"},
        {"symbol": "GAZP", "qty": "10", "price": "250"},
        {"symbol": "GAZP_SPBXM", "qty": "1", "price": "8"},  # the same paper on another exchange, in dollars
        {"symbol": "GAZP", "lots": "2", "price": "250"},  # two lots of ten pieces
    )
    portfolio = service.custom_portfolio(mine)
    rows = {row.uid: row for row in portfolio.securities}
    apple, gazp, gazp_spb = rows[data.AAPL["uid"]], rows[data.GAZP_TQBR["uid"]], rows[data.GAZP_SPB["uid"]]
    assert apple.currency == "USD" and apple.value == Decimal("2311.0")
    assert apple.value_pf == Decimal("2311.0") * data.USD_RATE
    assert apple.pnl == Decimal("511.0") * data.USD_RATE  # (231.10 − 180) × 10 dollars, at today's rate
    assert gazp.qty == 30 and gazp.currency == "RUB" and gazp.value == Decimal(7800) and gazp.pnl == 300
    assert gazp.kind == "share" and gazp_spb.currency == "USD" and gazp_spb.pnl == Decimal("-4.75") * data.USD_RATE
    (money,) = portfolio.cash
    assert money.currency == "USD" and money.value_pf == 100 * data.USD_RATE
    everything = (
        Decimal("2311.0") * data.USD_RATE + Decimal(7800) + Decimal("3.25") * data.USD_RATE + 100 * data.USD_RATE
    )
    assert portfolio.total == everything and portfolio.missing_rates == set()


def test_lots_need_the_lot_size(service, fake):
    fake.instruments = [
        {key: value for key, value in item.items() if key != "lot"} if item is data.GAZP_TQBR else item
        for item in data.INSTRUMENTS
    ]
    with pytest.raises(CliError, match="неизвестен размер лота"):
        service.custom_portfolio(own("mine", {}, {"symbol": "GAZP", "lots": "2", "price": "250"}))


def test_a_bond_is_priced_with_its_nominal_and_accrued_interest(service, fake):
    mine = own("bonds", {}, {"symbol": "SU26207RMFS4", "qty": "5", "price": "1000"})
    (bond,) = service.custom_portfolio(mine).securities
    assert bond.price == Decimal("1019.87")  # 1000 ₽ of nominal × 99.196 %, plus 27.91 ₽ of accrued coupon interest
    assert bond.value == Decimal("5099.35") and bond.pnl == Decimal("99.35") and bond.kind == "bond"
    requests = [body for method, body, _ in fake.calls if method == "BondBy"]
    assert requests == [{"id_type": "INSTRUMENT_ID_TYPE_UID", "id": data.BOND["uid"]}]  # snake-case, as the API wants

    fake.bonds.clear()  # the API no longer serves the terms: the bond cannot be priced honestly
    portfolio = service.custom_portfolio(mine)
    assert portfolio.securities[0].value is None and portfolio.total is None and portfolio.expected_yield is None
    assert portfolio.unpriced == ["SU26207RMFS4"]


def test_what_cannot_be_priced_or_converted_is_left_unknown_and_named(service, fake):
    euro = data.instrument("BBG00EEEEEE2", data._uid(33), "EURS", "TQBR", "Еврочип", "share", "EUR")
    fake.instruments += [data.PRICELESS, euro]
    fake.last_prices.append(data._price(euro, "100", data.ago(days=1)))
    mine = own(
        "mixed",
        {"TJS": "100"},
        {"symbol": "SBER", "qty": "10", "price": "250"},
        {"symbol": "NOPRICE", "qty": "1", "price": "10"},
        {"symbol": "EURS", "qty": "10", "price": "90"},
        {"symbol": "LKOH", "qty": "2"},  # no purchase price: the value is known, the profit is not
    )
    portfolio = service.custom_portfolio(mine)
    rows = {row.ticker: row for row in portfolio.securities}
    assert rows["NOPRICE"].price is None and rows["NOPRICE"].value is None
    assert portfolio.unpriced == ["NOPRICE"]
    assert rows["EURS"].value == 1000 and rows["EURS"].value_pf is None and rows["EURS"].pnl is None
    assert portfolio.missing_rates == {"EUR", "TJS"} and portfolio.cash[0].value_pf is None
    assert rows["LKOH"].value == 13960 and rows["LKOH"].pnl is None and portfolio.unset_cost == 1
    assert portfolio.total is None  # a part of it is unknown: the sum of the rest would be a wrong number
    # what can be said, is: the profit and the return of the positions that have both prices
    assert rows["SBER"].pnl == Decimal("512.00") == portfolio.expected_yield
    assert portfolio.securities_cost == 2500 and portfolio.pnl_pct == quantize(Decimal("512") / 2500 * 100, 4)


def test_a_free_position_costs_nothing_and_a_cash_only_portfolio_earns_nothing(service, fake):
    (sber,) = service.custom_portfolio(
        own("free", {"RUB": "100"}, {"symbol": "SBER", "qty": "10", "price": "0"})
    ).securities
    assert sber.avg_price == 0 and sber.pnl == sber.value and sber.pnl_pct is None  # a return on nothing is undefined

    fake.calls.clear()
    portfolio = service.custom_portfolio(own("cash", {"RUB": "100", "USD": "1"}))
    assert [row.currency for row in portfolio.cash] == ["RUB", "USD"] and portfolio.securities == []
    assert portfolio.expected_yield == 0 and portfolio.total == Decimal(100) + data.USD_RATE
    asked = [body["instrumentId"] for method, body, _ in fake.calls if method == "GetLastPrices"]
    assert asked == [[data.USD_PAIR["uid"], data.USD_PAIR_CLOSED["uid"]]]  # nothing to price: only the dollar's rate


def test_money_is_not_a_position(service, fake):
    fake.instruments.append(data.USD_PAIR)
    with pytest.raises(CliError) as info:
        service.custom_portfolio(own("mine", {}, {"symbol": "USD000UTSTOM", "qty": "100", "price": "70"}))
    assert "валюта" in info.value.message
    assert "--cash USD=100" in info.value.hint and "Свой портфель «mine»" in info.value.hint


def test_an_unknown_symbol_names_the_portfolio(service):
    with pytest.raises(InstrumentNotFound) as info:
        service.custom_portfolio(own("mine", {}, {"symbol": "NOPE", "qty": "1"}))
    assert "Свой портфель «mine»" in info.value.hint and "ti find" in info.value.hint


def test_own_portfolio_in_another_currency(service):
    portfolio = service.custom_portfolio(
        own("gold", {"RUB": "805"}, {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9000"}), "USD"
    )
    assert portfolio.currency == "USD"
    assert abs(portfolio.cash[0].value_pf - 10) < Decimal("1e-18")  # 805 ₽ at 80.5 ₽ per dollar
    assert abs(portfolio.total - (Decimal(10) + GOLD_PRICE / data.USD_RATE)) < Decimal("1e-18")


def test_an_old_price_is_marked_with_its_date(service, fake):
    old = data.ago(days=30).strftime("%Y-%m-%dT%H:%M:%SZ")
    fake.last_prices = [
        dict(item, time=old) if item.get("ticker") == "GLDRUB_TOM" else item for item in fake.last_prices
    ]
    portfolio = service.custom_portfolio(own("gold", {}, {"symbol": "GLDRUB_TOM", "qty": "1"}))
    assert list(portfolio.stale_prices) == ["GLDRUB_TOM"]  # still the last price there is, but no longer news
    assert portfolio.securities[0].value == GOLD_PRICE


def test_a_ticker_with_an_underscore_of_its_own_is_found_and_cached(service, fake):
    gold = service.resolve("GLDRUB_TOM")
    assert gold.name == "Золото" and gold.full_ticker == "GLDRUB_TOM_CETS"
    calls = len(fake.calls)
    assert service.resolve("GLDRUB_TOM") == gold
    assert service.resolve("GLDRUB_TOM_CETS") == gold
    assert len(fake.calls) == calls  # read from the cache under both spellings


def test_short_names_and_holdings(service):
    assert service.short_name(service.resolve("SBER")) == "SBER"  # the bare ticker means this very board
    assert service.short_name(service.resolve("SBER_TQBR")) == "SBER"
    assert service.short_name(service.resolve("TMON_TQTF")) == "TMON_TQTF"  # the bare ticker would mean another one
    assert service.short_name(service.resolve("GLDRUB_TOM")) == "GLDRUB_TOM"
    assert service.resolve_holding("GLDRUB_TOM").name == "Золото"  # a metal is an asset one can hold


# ---- a metal on a broker's own account ------------------------------------------------------------


def test_a_metal_on_a_brokers_account_is_an_asset_not_money(service, fake):
    """The API files gold under "currency". It is shown as grams with a price and a profit, apart from the money.

    No account holding a metal could be read live: the shape follows the instrument's card and the currency list.
    """
    fake.portfolios[IIS] = {
        **fake.portfolios[IIS],
        "positions": [*fake.portfolios[IIS]["positions"], data.metal(data.GOLD, "2", "9721", "10001.5", "561")],
    }
    portfolio = service.portfolio(service.select_account(IIS))
    gold = next(row for row in portfolio.rows if row.ticker == "GLDRUB_TOM")
    assert gold.kind == "metal" and gold.name == "Золото" and gold.currency == "RUB"
    assert gold.qty == 2 and gold.value == GOLD_VALUE and gold.pnl == 561 and gold.pnl_pct == GOLD_RETURN
    assert gold.value_pf == GOLD_VALUE and "GLD" not in portfolio.missing_rates  # not converted a second time
    assert [row.currency for row in portfolio.cash] == ["RUB"]
    assert portfolio.class_total("currency") == 1000
    assert portfolio.class_total("metal") == GOLD_VALUE
    assert portfolio.totals["currency"] is None  # the API's figure may count metals: the money is summed on its own


# ---- the commands ---------------------------------------------------------------------------------


def test_add_creates_a_portfolio_and_it_shows_like_an_account(env, capsys):
    assert env.run("custom", "add", "Gold", "GLDRUB_TOM@9736,9706", "--cash", "RUB=421.91") == 0
    out = capsys.readouterr().out
    saved = env.home / "config" / "portfolios" / "gold.json"
    assert f"Создан свой портфель «gold» — {saved}" in out
    assert f"+ GLDRUB_TOM  1 г по 9{NBSP}736,00{RUB}" in out
    assert f"+ GLDRUB_TOM  1 г по 9{NBSP}706,00{RUB}" in out
    assert "+ RUB         421,91" in out
    assert "Показать: ti portfolio -a gold" in out and "\x1b" not in out
    assert json.loads(saved.read_text(encoding="utf-8")) == {"cash": {"RUB": "421.91"}, "positions": GOLD_PURCHASES}

    assert env.run("portfolio", "-a", "gold") == 0
    out = capsys.readouterr().out
    assert "ПОРТФЕЛЬ · Свой портфель · gold" in out
    assert "ДРАГМЕТАЛЛЫ" in out and "GLDRUB_TOM" in out and "Золото" in out and "2 г" in out
    for expected in (
        f"9{NBSP}721,00{RUB}",
        f"10{NBSP}001,50{RUB}",
        f"20{NBSP}003,00{RUB}",
        "97,93%",  # the metal
        f"421,91{RUB}",
        "2,07%",  # the money
        f"20{NBSP}424,91{RUB}",
        f"+561,00{RUB}",
        "+2,89%",  # the total
    ):
        assert expected in out, expected
    assert f"Прим.: Свой портфель, файл: {saved}" in out
    assert not any(line.endswith(" ") for line in out.splitlines())

    assert env.run("pnl", "-a", "gold") == 0
    out = capsys.readouterr().out
    assert "ДОХОДНОСТЬ · Свой портфель · gold" in out
    assert f"+561,00{RUB}" in out and "+2,89%" in out
    assert f"19{NBSP}442,00{RUB}" in out  # what two grams cost
    assert "Драгметаллы" in out
    methods = env.fake.methods()
    assert "GetPortfolio" not in methods and "GetAccounts" not in methods


@pytest.mark.parametrize(
    ("argv", "words"),
    [
        (("custom", "add", "12", "SBER:1@5"), "Недопустимое имя"),
        (("custom", "add", "gold"), "Нечего добавлять"),
        (("custom", "add", "gold", "SBER"), "не хватает количества"),
        (("custom", "add", "gold", "SBER:7@10,20,30"), "поровну"),
        (("custom", "add", "gold", "SBER:1@5", "--cash", "421.91"), "Не понял"),
        (("custom", "add", "gold", "--cash", "GLD=2"), "драгметалл"),
        (("custom", "remove", "gold", "SBER"), "не найден"),
        (("custom", "remove", "gold", "RUB", "--qty", "0"), "Некорректное количество"),
        (("custom", "list", "gold"), "не найден"),
        (("custom", "delete", "gold"), "не найден"),
    ],
)
def test_commands_refuse_what_they_cannot_mean(env, capsys, argv, words):
    assert env.run(*argv) == 1
    assert words in capsys.readouterr().err
    assert not (env.home / "config" / "portfolios" / "gold.json").exists()


def test_add_checks_every_symbol_before_writing_and_names_the_portfolio(env, capsys):
    assert env.run("custom", "add", "gold", "NOPE:1@5", "--cash", "RUB=100") == 1
    err = capsys.readouterr().err
    assert "не найден" in err and "Свой портфель «gold»" in err
    assert not (env.home / "config" / "portfolios").exists()  # the money of the same command was not saved either

    assert env.run("custom", "add", "gold", "DUAL:1@5") == 1  # only the user can tell the two papers apart
    err = capsys.readouterr().err
    assert "нескольким" in err and "DUAL_TQBR" in err and "DUAL_TQCB" in err

    env.fake.instruments.append(data.USD_PAIR)
    assert env.run("custom", "add", "gold", "USD000UTSTOM:100@70") == 1
    err = capsys.readouterr().err
    assert "валюта" in err and "--cash USD=100" in err
    assert custom.find("gold") is None


def test_add_keeps_what_was_there_and_stores_boards_under_clear_names(env, capsys):
    assert env.run("custom", "add", "mix", "TMON:1л@10.05", "tmon_tqtf:2л@10", "--cash", "USD=100,50") == 0
    out = capsys.readouterr().out
    assert "Создан свой портфель «mix»" in out
    assert f"+ TMON        1 лот. (лот = 1000 шт) по 10,05{RUB}" in out  # the lot size is shown, to be checked
    assert f"+ TMON_TQTF   2 лот. (лот = 1000 шт) по 10,00{RUB}" in out
    assert "+ USD         100,50" in out
    assert env.run("custom", "add", "mix", "SBER:10@250.50", "--cash", "USD=10") == 0
    out = capsys.readouterr().out
    assert "Добавлено в свой портфель «mix»" in out
    assert f"+ SBER        10 шт по 250,50{RUB}" in out
    assert "+ USD         10,00" in out  # what this command added; the file holds the sum
    stored = [(item.symbol, item.qty, item.price, item.in_lots) for item in custom.load("mix").purchases]
    assert stored == [
        ("TMON", 1, Decimal("10.05"), True),
        ("TMON_TQTF", 2, Decimal(10), True),
        ("SBER", 10, Decimal("250.50"), False),
    ]
    assert custom.load("mix").cash == {"USD": Decimal("110.50")}


def test_add_keeps_a_long_ticker_apart_from_the_quantity(env, capsys):
    assert env.run("custom", "add", "bonds", "SU26207RMFS4:2@992.30") == 0
    out = capsys.readouterr().out
    assert (
        f"+ SU26207RMFS4 2 шт по 992,30{RUB}" in out
    )  # the ticker fills its column whole: a space still parts the two


def test_remove_takes_away_and_the_rest_is_shown(env, capsys):
    env.run("custom", "add", "gold", "GLDRUB_TOM@9736,9706", "--cash", "RUB=421.91")
    env.run("custom", "add", "gold", "GLDRUB_TOM:1@9990")
    capsys.readouterr()
    assert env.run("custom", "remove", "gold", "gldrub_tom", "--qty", "2") == 0
    out = capsys.readouterr().out
    assert "Убрано из «gold»: gldrub_tom (2)" in out and "ti portfolio -a gold" in out
    assert [(item.qty, item.price) for item in custom.load("gold").purchases] == [
        (1, Decimal(9990))
    ]  # the two oldest grams went
    assert env.run("custom", "remove", "gold", "RUB") == 0
    assert custom.load("gold").cash == {}


def test_a_title_names_the_portfolio_on_the_screen_and_the_name_stays_for_commands(env, capsys):
    env.run("custom", "add", "gold", "GLDRUB_TOM@9736,9706", "--cash", "RUB=421.91")
    capsys.readouterr()
    saved = env.home / "config" / "portfolios" / "gold.json"

    assert env.run("custom", "title", "gold", " ИИС *1234 ") == 0
    out = capsys.readouterr().out
    assert f"Свой портфель «gold» теперь называется «ИИС *1234» — {saved}" in out
    assert json.loads(saved.read_text(encoding="utf-8"))["title"] == "ИИС *1234"
    assert env.run("portfolio", "-a", "gold") == 0  # the commands still take the name
    out = capsys.readouterr().out
    assert "ПОРТФЕЛЬ · ИИС *1234 · gold" in out and f"20{NBSP}424,91{RUB}" in out  # and the figures as before
    assert env.run("portfolio", "-a", "gold", "--json") == 0
    assert json.loads(capsys.readouterr().out)["account"] == {"id": "gold", "name": "ИИС *1234", "type": "custom"}
    assert env.run("pnl", "-a", "gold") == 0
    assert "ДОХОДНОСТЬ · ИИС *1234 · gold" in capsys.readouterr().out
    assert env.run("custom", "list") == 0
    out = capsys.readouterr().out
    assert re.search(r"gold\s+ИИС \*1234\s+2\s+RUB 421,91", out) and "Название" in out  # a column of its own
    assert env.run("custom", "list", "gold", "--json") == 0
    assert json.loads(capsys.readouterr().out) == {
        "title": "ИИС *1234",
        "cash": {"RUB": "421.91"},
        "positions": GOLD_PURCHASES,
        "name": "gold",
    }
    assert env.run("accounts", "--json") == 0
    own = json.loads(capsys.readouterr().out)[-1]  # next to the accounts: where an account has its name
    assert own["id"] == "gold" and own["name"] == "ИИС *1234" and own["note"] == ""

    for typed in ("x" * 41, "две\nстроки"):  # one line that fits a table
        assert env.run("custom", "title", "gold", typed) == 1
        assert "Некорректное название" in capsys.readouterr().err
    assert custom.load("gold").title == "ИИС *1234"  # refused: the file is as it was
    assert env.run("custom", "title", "nosuch", "ИИС") == 1
    assert "не найден" in capsys.readouterr().err

    assert env.run("custom", "title", "gold") == 0  # no title given: «Свой портфель» again
    out = capsys.readouterr().out
    assert "Название своего портфеля «gold» убрано" in out
    assert "title" not in json.loads(saved.read_text(encoding="utf-8"))
    assert env.run("portfolio", "-a", "gold") == 0
    assert "ПОРТФЕЛЬ · Свой портфель · gold" in capsys.readouterr().out


def test_list_shows_what_is_written(env, capsys):
    assert env.run("custom", "list") == 0
    assert "Своих портфелей пока нет" in capsys.readouterr().out
    env.run("custom", "add", "gold", "GLDRUB_TOM@9736,9706", "--cash", "RUB=421.91")
    env.run("custom", "add", "model", "SBER:10@250.50")
    capsys.readouterr()
    assert env.run("custom", "list") == 0
    out = capsys.readouterr().out
    assert "СВОИ ПОРТФЕЛИ" in out and "ti custom add" in out
    assert out.index("gold") < out.index("model")  # by name
    assert "RUB 421,91" in out  # the money of the first portfolio

    assert env.run("custom", "list", "model") == 0
    out = capsys.readouterr().out
    path = env.home / "config" / "portfolios" / "model.json"
    assert "СВОЙ ПОРТФЕЛЬ «model»" in out and str(path) in out
    assert (
        "SBER" in out and "250,50" in out and re.search(r"^  SBER\s+10\s+250,50$", out, re.M)
    )  # pieces carry no unit here


def test_delete_asks_unless_told_yes(env, capsys, monkeypatch):
    env.run("custom", "add", "gold", "--cash", "RUB=1")
    capsys.readouterr()

    class Keyboard(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", Keyboard("n\n"))
    assert env.run("custom", "delete", "gold") == 0
    assert "Отменено" in capsys.readouterr().out and custom.find("gold") is not None

    monkeypatch.setattr("sys.stdin", Keyboard("да\n"))
    assert env.run("custom", "delete", "gold") == 0
    assert "удалён" in capsys.readouterr().out and custom.find("gold") is None

    env.run("custom", "add", "gold", "--cash", "RUB=1")
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO())  # nobody is at the keyboard: the question has no answer
    assert env.run("custom", "delete", "gold") == 1
    assert "не терминал" in capsys.readouterr().err and custom.find("gold") is not None
    assert env.run("custom", "delete", "gold", "--yes") == 0
    assert custom.find("gold") is None


def test_an_own_portfolio_can_be_the_default(env, capsys):
    env.run("custom", "add", "gold", "GLDRUB_TOM:1@9736", "--cash", "RUB=421.91")
    capsys.readouterr()
    assert env.run("use", "gold") == 0
    assert "свой портфель «gold»" in capsys.readouterr().out
    assert json.loads(env.config.read_text(encoding="utf-8"))["account"] == "gold"
    assert env.run("portfolio") == 0 and "Свой портфель" in capsys.readouterr().out
    assert env.run("pnl") == 0 and "Свой портфель" in capsys.readouterr().out

    assert env.run("accounts") == 0
    out = capsys.readouterr().out
    assert "СЧЕТА" in out and "4011111111" in out and "СВОИ ПОРТФЕЛИ" in out and "gold" in out
    assert env.run("accounts", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in payload] == ["4011111111", "4022222222", "4033333333", "gold"]
    assert payload[-1] == {
        "id": "gold",
        "name": "",  # no title was given
        "type": "custom",
        "note": "",
        "cash": {"RUB": "421.91"},
        "positions": [{"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"}],
    }

    assert env.run("use", "1") == 0  # a number is still an account
    assert "Брокерский счёт" in capsys.readouterr().out
    assert env.run("use", "gold") == 0
    capsys.readouterr()
    assert env.run("custom", "delete", "gold", "--yes") == 0
    assert "account" not in json.loads(env.config.read_text(encoding="utf-8"))  # it will not answer as the default


def test_an_unknown_account_and_a_damaged_portfolio_say_where_to_look(env, capsys):
    assert env.run("portfolio", "-a", "nosuch") == 1
    err = capsys.readouterr().err
    assert "«nosuch» не найден" in err and "ti accounts" in err and "ti custom list" in err

    (env.home / "config" / "portfolios").mkdir(parents=True)
    (env.home / "config" / "portfolios" / "broken.json").write_text("{oops", encoding="utf-8")
    assert env.run("portfolio", "-a", "broken") == 1
    assert "Не удалось прочитать" in capsys.readouterr().err
    assert env.run("custom", "list") == 0
    assert "broken.json: не читается" in capsys.readouterr().out


def test_own_portfolio_in_json(env, capsys):
    env.run("custom", "add", "gold", "GLDRUB_TOM@9736,9706", "--cash", "RUB=421.91", "--json")
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"name": "gold", "cash": {"RUB": "421.91"}, "positions": GOLD_PURCHASES}

    assert env.run("portfolio", "-a", "gold", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["account"] == {"id": "gold", "name": "", "type": "custom"}
    assert payload["source"].endswith("gold.json")
    assert payload["total_amount"] == "20424.91" and payload["expected_yield"] == "561.00"
    gold, money = payload["positions"]
    assert gold["type"] == "metal" and gold["name"] == "Золото" and gold["quantity"] == "2"
    assert gold["average_price"] == "9721.00" and gold["price"] == "10001.5"  # the average is kept in kopecks
    assert gold["value"] == "20003.0" and gold["expected_yield"] == "561.00" and gold["pnl_pct"] == f"{GOLD_RETURN}"
    assert money["type"] == "currency" and money["currency"] == "RUB" and money["quantity"] == "421.91"


def test_custom_alone_shows_its_own_help(capsys):
    assert cli.main(["custom"]) == 2
    out = capsys.readouterr().out
    assert all(word in out for word in ("list", "add", "remove", "delete"))


def test_metal_is_a_kind_of_its_own_on_screen(env, capsys):
    env.run("custom", "add", "gold", "GLDRUB_TOM:1@9736")
    capsys.readouterr()
    assert env.run("find", "GLDRUB", "--kind", "metal") == 0
    out = capsys.readouterr().out
    assert "НАЙДЕНО ПО ЗАПРОСУ «GLDRUB»: 1" in out and "драгметалл" in out
    assert env.run("quote", "GLDRUB_TOM") == 0
    assert "драгметалл" in capsys.readouterr().out
    assert env.run("chart", "GLDRUB_TOM", "-p", "3M") == 0
    out = capsys.readouterr().out
    assert "GLDRUB_TOM_CETS · Золото" in out and "свечи" in out


def test_colors_change_nothing_in_an_own_portfolio(env, capsys):
    env.run("custom", "add", "gold", "GLDRUB_TOM@9736,9706", "--cash", "RUB=421.91")
    capsys.readouterr()
    for argv in (("portfolio", "-a", "gold"), ("pnl", "-a", "gold"), ("custom", "list"), ("accounts",)):
        assert env.run(*argv) == 0
        plain = capsys.readouterr().out
        assert env.run(*argv, "--color", "always") == 0
        colored = capsys.readouterr().out
        assert "\x1b[" not in plain and "\x1b[" in colored
        assert re.sub(r"\x1b\[[0-9;]*m", "", colored) == plain
