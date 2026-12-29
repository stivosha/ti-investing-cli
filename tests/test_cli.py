import io
import json
import re
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

import pytest

from tinvest_cli import cli
from tinvest_cli.ansi import Palette
from tinvest_cli.values import MSK, parse_ts

from . import data

NBSP = "\u00a0"
RUB = f"{NBSP}₽"
TOTAL = f"535{NBSP}905,42{RUB}"
PROFIT = f"+63{NBSP}914,25{RUB}"


def test_help_lists_commands(capsys):
    with pytest.raises(SystemExit) as info:
        cli.main(["--help"])
    assert info.value.code == 0
    out = capsys.readouterr().out
    for word in ("portfolio", "pnl", "chart", "quote", "find", "login", "doctor", "custom"):
        assert word in out


def test_no_command_shows_help(capsys):
    assert cli.main([]) == 2
    assert "КОМАНДА" in capsys.readouterr().out


def test_accounts(env, capsys):
    assert env.run("accounts") == 0
    out = capsys.readouterr().out
    assert "4011111111" in out and "4022222222" in out and "ИИС" in out and "Старый счёт" in out
    assert "\x1b" not in out  # piped output is never colored
    assert env.fake.methods() == ["GetAccounts"]


def test_accounts_json_and_forced_color(env, capsys):
    assert env.run("accounts", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert [account["id"] for account in payload] == ["4011111111", "4022222222", "4033333333"]
    assert payload[0]["type"] == "tinkoff" and payload[2]["status"] == "closed"
    assert env.run("accounts", "--color", "always") == 0
    assert "\x1b[" in capsys.readouterr().out


def test_portfolio_table(env, capsys):
    assert env.run("portfolio", "-a", "1") == 0
    out = capsys.readouterr().out
    for expected in (
        "ПОРТФЕЛЬ",
        "Брокерский счёт",
        "АКЦИИ",
        "ОБЛИГАЦИИ",
        "ФОНДЫ",
        "ДЕНЕЖНЫЕ СРЕДСТВА",
        "В РАСЧЁТАХ",
        "СТРУКТУРА",
        "SBER",
        "Сбербанк",
        "LKOH",
        "AAPL",
        "Apple",
        "SU26207RMFS4",
        "TMON",
        "150 шт*",
        "SBER: заблокировано 10 шт",
        f"3{NBSP}466,50{NBSP}$",  # value in the instrument's currency
        f"279{NBSP}053,25{RUB}",  # and in the portfolio's
        f"1{NBSP}020,00{NBSP}$",  # dollars on the account, in dollars
        f"82{NBSP}110,00{RUB}",  # and at the broker's price
        TOTAL,
        PROFIT,
    ):
        assert expected in out, expected
    assert "SBERP" not in out  # the zero-quantity position is not shown
    assert "Нет курса" not in out
    assert re.search(rf"^\s+◆\s+RUB\s+12{NBSP}345,67{NBSP}₽\s+—", out, re.M)  # no lower-case "rub" leaks
    requests = {method: body for method, body, _ in env.fake.calls}
    assert requests["GetPortfolio"] == {"accountId": "4011111111", "currency": "RUB"}
    assert env.fake.calls[0][0] == "GetAccounts"  # the account is resolved, and named, before its portfolio loads


def test_portfolio_says_what_it_could_not_price_or_convert(env, capsys):
    """A euro bond with no euro pair left, and a blocked lot of an instrument whose card is unavailable."""
    env.fake.instruments.append(data.EUR_BOND)
    env.fake.instruments = [item for item in env.fake.instruments if item["ticker"] != "GAZP"]
    env.fake.portfolios["4011111111"]["positions"].append(
        data.position(data.GAZP_TQBR, "100", "250", "260", "1000", blocked_lots="2")
    )
    assert env.run("portfolio", "-a", "1") == 0
    out = capsys.readouterr().out
    assert "GAZP: заблокировано 2 лот." in out  # the lot size is unknown, so lots are reported as lots
    assert "Не удалось получить карточку инструмента для 1 поз." in out
    assert "Нет курса" not in out  # the euro cash on this account prices everything in euro

    # the second account holds no euro: its euro bond cannot be converted at all
    env.fake.portfolios["4022222222"]["positions"].append(data.position(data.EUR_BOND, "10", "100", "101", "10"))
    assert env.run("portfolio", "-a", "2") == 0
    out = capsys.readouterr().out
    assert "RU000A0000E1" in out and "Еврооблигация" in out
    assert "Нет курса для EUR: стоимость и доля в RUB не показаны" in out
    assert env.run("portfolio", "-a", "2", "--json") == 0
    assert json.loads(capsys.readouterr().out)["missing_fx_rates"] == ["EUR"]


def test_icons_explain_the_shapes_and_remember_the_switch(env, capsys, monkeypatch):
    assert env.run("icons") == 0
    out = capsys.readouterr().out
    assert "сейчас: вкл" in out and "Выключить: ti icons off" in out
    for shape in ("●", "■", "▲", "◆"):
        assert shape in out
    assert not env.config.exists()  # looking chooses nothing

    monkeypatch.setenv("COLORTERM", "truecolor")  # a terminal of any shade: the icon comes in the icon's own colour
    assert env.run("portfolio", "-a", "1", "--color", "always") == 0
    out = capsys.readouterr().out
    circle = r"^\s+\x1b\[38;2;227;29;36m●\x1b\[0m\s+\x1b\[1mLKOH\x1b\[0m\s+Лукойл\s+10 шт"
    assert re.search(circle, out, re.M)  # the red circle of Lukoil, first in its line

    assert env.run("icons", "off") == 0
    out = capsys.readouterr().out
    assert "сейчас: выкл" in out and "Включить: ti icons on" in out and f"Запомнено в {env.config}" in out
    assert json.loads(env.config.read_text(encoding="utf-8")) == {"icons": "off"}
    assert env.run("portfolio", "-a", "1") == 0
    out = capsys.readouterr().out
    assert "●" not in out and "■" not in out and re.search(r"LKOH\s+Лукойл\s+10 шт", out)

    assert env.run("icons", "on") == 0
    capsys.readouterr()
    assert json.loads(env.config.read_text(encoding="utf-8")) == {"icons": "on"}

    env.config.write_text(json.dumps({"icons": "sparkles", "account": "1"}), encoding="utf-8")
    assert env.run("portfolio") == 0  # a value that says no clear "off" hides nothing, and the rest of the file counts
    assert "●" in capsys.readouterr().out

    with pytest.raises(SystemExit) as left:
        env.run("icons", "maybe")
    assert left.value.code == 2 and "invalid choice" in capsys.readouterr().err


def test_portfolio_json(env, capsys):
    assert env.run("portfolio", "-a", "1", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["account"]["id"] == "4011111111" and payload["currency"] == "RUB"
    assert payload["total_amount"] == "535905.42" and len(payload["positions"]) == 9
    assert payload["totals_by_type"]["share"] == "394033.25"


def test_portfolio_sorting(env, capsys):
    assert env.run("portfolio", "-a", "1", "--sort", "ticker", "--asc") == 0
    table = capsys.readouterr().out.split("ОБЛИГАЦИИ")[0]
    assert table.index("AAPL") < table.index("LKOH") < table.index("SBER")


def test_portfolio_needs_an_account_choice(env, capsys):
    assert env.run("portfolio") == 1
    err = capsys.readouterr().err
    assert "Несколько счетов" in err and "ti use" in err


def test_use_remembers_the_account(env, capsys):
    assert env.run("portfolio") == 1
    assert env.run("use", "2") == 0
    assert json.loads(env.config.read_text(encoding="utf-8"))["account"] == "4022222222"
    capsys.readouterr()
    assert env.run("portfolio") == 0
    assert "4022222222" in capsys.readouterr().out
    assert env.run("use", "9") == 1


def test_account_from_environment_and_flag(env, monkeypatch, capsys):
    monkeypatch.setenv("TINVEST_ACCOUNT", "4022222222")
    assert env.run("portfolio") == 0
    assert "4022222222" in capsys.readouterr().out
    assert env.run("portfolio", "-a", "1") == 0
    assert "4011111111" in capsys.readouterr().out


def test_unknown_account(env, capsys):
    assert env.run("portfolio", "-a", "9") == 1
    err = capsys.readouterr().err
    assert "не найден" in err and "ti accounts" in err


def test_pnl(env, capsys):
    assert env.run("pnl", "-a", "1") == 0
    out = capsys.readouterr().out
    assert "ДОХОДНОСТЬ" in out and "Нереализованная прибыль" in out
    assert PROFIT in out and "+18,52%" in out and f"345{NBSP}200,50{RUB}" in out
    assert not any(line.endswith(" ") for line in out.splitlines())  # no trailing padding spaces
    assert "ПО КЛАССАМ АКТИВОВ" in out
    table = out.split("ПО КЛАССАМ АКТИВОВ")[0]
    assert table.index("AAPL") < table.index("SBER") < table.index("LKOH")  # by profit, best first
    assert f"-1{NBSP}405,00{RUB}" in table and "-1,97%" in table


def test_pnl_limit_and_sort(env, capsys):
    assert env.run("pnl", "-a", "1", "--limit", "2", "--sort", "value") == 0
    table = capsys.readouterr().out.split("ПО КЛАССАМ АКТИВОВ")[0]
    assert "AAPL" in table and "LKOH" in table and "SBER" not in table  # the two largest positions


def test_a_board_that_stopped_trading_is_not_shown_as_if_it_traded(env, capsys):
    """The live API keeps boards that have not traded for months; a short window must not slide back into that."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=200)
    env.fake.candles = [candle for candle in env.fake.candles if parse_ts(candle["time"]) < cutoff]
    assert env.run("chart", "SBER", "-p", "5d") == 1
    err = capsys.readouterr().err
    assert "нет свечей за период" in err and "ti find SBER" in err
    assert env.run("chart", "SBER", "-p", "1y") == 0  # a long window does reach that history, and says so
    out = capsys.readouterr().out
    assert "торгов на этой площадке не было с" in out and "ti find SBER" in out


@pytest.mark.parametrize(
    "argv",
    [
        ("chart", "SBER"),
        ("chart", "SBER", "-s", "candles", "-p", "3M"),
        ("chart", "SBER", "--ma", "20,50", "--volume", "-p", "6M"),
        ("chart", "SBER", "-p", "all", "--width", "160"),
        ("chart", "SBER", "--from", "2026-01-05", "--to", "2026-02-27", "-i", "1h"),
        ("chart", "SBER", "-p", "1d", "-i", "5m"),  # a weekend: the window steps back until it has data
        ("chart", "sber_tqbr", "-p", "5d", "--height", "12"),
    ],
)
def test_chart_variants(env, capsys, argv):
    assert env.run(*argv) == 0
    out = capsys.readouterr().out
    assert "SBER_TQBR · Сбербанк" in out, argv
    assert "свечи" in out and "за период" in out
    assert "\x1b" not in out
    assert len(out.splitlines()[-1].split()) >= 2  # the time axis always carries several labels
    assert max(map(len, out.splitlines())) <= 160


def test_chart_json(env, capsys):
    assert env.run("chart", "SBER", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["instrument"] == "SBER_TQBR" and payload["interval"] == "1d"
    assert 200 <= len(payload["candles"]) <= 270
    assert set(payload["candles"][0]) == {"time", "open", "high", "low", "close", "volume", "complete"}


def history(env, low: str, high: str) -> None:
    """Candles that never leave a range, one for every working day from 2025 on: what the fake API then serves."""
    day, candles = date(2025, 1, 1), []
    while day < date.today():
        if day.weekday() < 5:
            candles.append(
                {
                    "open": data.quote(high),
                    "high": data.quote(high),
                    "low": data.quote(low),
                    "close": data.quote(low),
                    "volume": "1000000",
                    "time": f"{day.isoformat()}T00:00:00Z",
                    "isComplete": True,
                    "candleSource": "CANDLE_SOURCE_EXCHANGE",
                }
            )
        day += timedelta(days=1)
    env.fake.candles = candles


def test_chart_with_the_average_price_paid(env, capsys):
    def legend(number: str, unit: str = "₽") -> str:
        return "┄ средняя " + number.replace(" ", NBSP) + NBSP + unit

    history(env, "200", "320")  # a year of candles that has 258.40, the average of Sberbank, inside
    assert env.run("chart", "SBER", "--avg", "-a", "4011111111") == 0
    out = capsys.readouterr().out
    assert legend("258,40") in out and "графика" not in out
    assert any(line.startswith("258,40 ┤") for line in out.splitlines()) and "Прим.:" not in out

    history(env, "290", "310")  # far below a year of them: named in the heading, and not drawn
    assert env.run("chart", "SBER", "--avg", "-a", "4011111111") == 0
    out = capsys.readouterr().out
    assert legend("258,40") + " (ниже графика)" in out
    assert not any(line.startswith("258,40 ") for line in out.splitlines())

    assert env.run("chart", "SBER", "--avg", "-a", "all") == 0  # everything together: blended by quantity
    assert legend("257,41") in capsys.readouterr().out
    env.run("custom", "add", "gold", "GLDRUB_TOM:2@9721.5")
    assert env.run("chart", "GLDRUB_TOM", "--avg", "-a", "gold") == 0  # the user's own portfolio too
    assert legend("9 721,50") in capsys.readouterr().out

    assert env.run("chart", "SBERP", "--avg", "-a", "4011111111") == 0  # not held: said, and the chart is still there
    out = capsys.readouterr().out
    assert "SBERP_TQBR · Сбербанк (прив.)" in out and "средняя" not in out.replace("линии средней", "")
    assert "Прим.: в портфеле «Брокерский счёт» нет SBERP_TQBR с ценой покупки — линии средней цены нет" in out


def test_chart_without_avg_reads_no_portfolio_and_json_names_the_average(env, capsys):
    assert env.run("chart", "SBER") == 0
    capsys.readouterr()
    assert "GetPortfolio" not in env.fake.methods()  # the line is asked for: no portfolio is read without it
    assert env.run("chart", "SBER", "--json") == 0
    assert json.loads(capsys.readouterr().out)["average"] is None
    assert env.run("chart", "SBER", "--json", "--avg", "-a", "4022222222") == 0
    assert json.loads(capsys.readouterr().out)["average"] == "250"  # with the digits the API sent


def test_what_does_not_fit_the_heading_gives_way_whole(env, capsys):
    def facts() -> str:
        return next(line for line in capsys.readouterr().out.splitlines() if "закр" in line)

    env.run("chart", "SBER", "--width", "60")
    narrow = facts()
    assert "за период" in narrow and "мин" in narrow and "макс" not in narrow  # the last of it gives way first
    env.run("chart", "SBER", "--width", "140")
    assert "макс" in facts()
    env.run("chart", "SBER", "--avg", "-a", "4011111111", "--width", "120")
    with_average = facts()
    assert "средняя" in with_average and "макс" in with_average and len(with_average) <= 120  # the legend stays


def test_chart_rejects_bad_options(env, capsys):
    assert env.run("chart", "SBER", "-p", "fortnight") == 1
    assert "период" in capsys.readouterr().err
    assert env.run("chart", "SBER", "--ma", "x") == 1
    assert "скользящей средней" in capsys.readouterr().err
    assert env.run("chart", "SBER", "--width", "30") == 1
    assert "колонок" in capsys.readouterr().err


def test_chart_unknown_and_ambiguous_instruments(env, capsys):
    assert env.run("chart", "NOPE") == 1
    assert "не найден" in capsys.readouterr().err
    assert env.run("chart", "DUAL") == 1  # a share and a bond of the same name: only the user can choose
    err = capsys.readouterr().err
    assert "нескольким" in err and "DUAL_TQBR" in err and "DUAL_TQCB" in err
    assert env.run("chart", "GAZP", "-p", "1y") == 0  # one paper on two exchanges is no question at all
    assert "GAZP_TQBR" in capsys.readouterr().out


def test_quotes(env, capsys):
    env.fake.candles = data.daily_candles("295", "301.20")  # yesterday's close, then the session so far
    assert env.run("quote", "SBER", "LKOH") == 0
    out = capsys.readouterr().out
    assert f"301,20{RUB}" in out and f"6{NBSP}980,00{RUB}" in out
    deal = parse_ts(data.LAST_PRICES[0]["time"]).astimezone(MSK).strftime("%d.%m.%Y %H:%M:%S")
    assert deal in out  # the API's UTC time, shown in Moscow time
    assert "За день" in out and "+2,10%" in out  # the last price against the close of the session before
    env.fake.candles = data.daily_candles("310", "301.20")
    assert env.run("quote", "SBER") == 0
    assert "-2,84%" in capsys.readouterr().out
    env.fake.candles = data.daily_candles("301.20")  # a first session has nothing before it
    assert env.run("quote", "SBER") == 0
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if "SBER" in line)
    assert line.split(RUB)[1].split()[0] == "—"

    assert env.run("quote", "SU26207RMFS4") == 0
    assert re.search(
        r"SU26207RMFS4\s+ОФЗ 26207\s+облигация\s+99,196%", capsys.readouterr().out
    )  # in percent of its nominal


def test_quotes_json_names_the_move_of_the_day(env, capsys):
    env.fake.candles = data.daily_candles("295", "0", "301.20")  # a zero price is bad data, not a session
    assert env.run("quote", "SBER", "TMON_TQBR", "--json") == 0
    sber, fund = json.loads(capsys.readouterr().out)  # as many objects as instruments asked for, in that order
    assert (sber["ticker"], sber["class_code"], sber["name"]) == ("SBER", "TQBR", "Сбербанк")
    assert (sber["type"], sber["currency"], sber["figi"]) == ("share", "RUB", data.SBER["figi"])
    assert sber["uid"] == data.SBER["uid"] and sber["time"] == data.LAST_PRICES[0]["time"]
    assert (sber["price"], sber["previous_close"], sber["change"], sber["change_pct"]) == (
        "301.2",
        "295",
        "6.2",
        "2.1017",
    )
    assert (fund["ticker"], fund["price"], fund["time"], fund["change_pct"]) == ("TMON", None, None, None)
    env.fake.candles = data.daily_candles("301.20")
    assert env.run("quote", "SBER", "--json") == 0
    (only,) = json.loads(capsys.readouterr().out)
    assert (only["price"], only["previous_close"], only["change"], only["change_pct"]) == ("301.2", None, None, None)


def test_find(env, capsys):
    assert env.run("find", "газ") == 0
    out = capsys.readouterr().out
    assert "НАЙДЕНО ПО ЗАПРОСУ «газ»: 2" in out and "GAZP" in out
    assert env.run("find", "SBER", "--kind", "bond") == 0
    assert "НАЙДЕНО ПО ЗАПРОСУ «SBER»: 0" in capsys.readouterr().out


def test_find_json_lists_what_the_table_shows(env, capsys):
    assert env.run("find", "газ", "--json") == 0
    found = json.loads(capsys.readouterr().out)
    assert [item["ticker"] for item in found] == ["GAZP", "GAZP"]  # the main board comes first
    gazp = found[0]
    assert (gazp["class_code"], gazp["name"], gazp["type"], gazp["api_trade"]) == ("TQBR", "Газпром", "share", True)
    assert (gazp["figi"], gazp["uid"]) == (data.GAZP_TQBR["figi"], data.GAZP_TQBR["uid"])
    assert env.run("find", "SBER", "--kind", "bond", "--json") == 0
    assert json.loads(capsys.readouterr().out) == []
    assert env.run("find", "SBER", "--limit", "2", "--json") == 0
    assert len(json.loads(capsys.readouterr().out)) == 2
    assert env.run("find", "SBER", "--limit", "0", "--json") == 1
    assert "≥ 1" in capsys.readouterr().err


def test_bad_token_is_explained(no_token_env, capsys):
    assert no_token_env.run("portfolio", "--token", "t.bad") == 1
    err = capsys.readouterr().err
    assert "токен не найден или не активен" in err and "ti login" in err


def test_missing_token_gives_a_hint(no_token_env, capsys):
    assert no_token_env.run("portfolio") == 1
    err = capsys.readouterr().err
    assert "Токен не найден" in err and "ti login" in err
    assert no_token_env.fake.calls == []


def test_login_verifies_saves_and_logout_removes(no_token_env, capsys):
    env = no_token_env
    assert env.run("login", "--token", "t.good") == 0
    out = capsys.readouterr().out
    assert "Токен принят" in out and "4011111111" in out
    assert json.loads(env.config.read_text(encoding="utf-8")) == {"token": "t.good"}
    assert env.config.stat().st_mode & 0o777 == 0o600  # the file holds a secret
    assert env.run("logout") == 0
    assert json.loads(env.config.read_text(encoding="utf-8")) == {}
    assert env.run("logout") == 0


def test_login_rejects_an_invalid_token(no_token_env, capsys):
    env = no_token_env
    assert env.run("login", "--token", "t.bad") == 1
    assert "не сохранён" in capsys.readouterr().err
    assert "token" not in json.loads(env.config.read_text(encoding="utf-8"))


def test_login_reads_the_token_from_piped_stdin(no_token_env, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("Bearer t.good\n"))
    assert no_token_env.run("login") == 0
    assert json.loads(no_token_env.config.read_text(encoding="utf-8")) == {"token": "t.good"}


def test_doctor(no_token_env, capsys):
    env = no_token_env
    assert env.run("doctor", "--token", "t.good") == 0
    out = capsys.readouterr().out
    assert out.count("✓") == 3 and "✗" not in out
    assert "НУЦ Минцифры" in out and "API отвечает" in out
    assert env.run("doctor", "--token", "t.bad") == 1
    out = capsys.readouterr().out
    assert out.count("✓") == 2 and "токен не найден или не активен" in out


def test_retry_after_transient_failure(env, capsys):
    env.fake.failures = [(503, {"code": 14, "message": "unavailable"})]
    assert env.run("accounts") == 0
    assert "4011111111" in capsys.readouterr().out
    assert len(env.fake.calls) == 2


def test_explicit_base_url_must_not_leak_the_token_over_plain_http(env, capsys):
    assert cli.main(["accounts", "--base-url", "http://example.com/rest"]) == 1
    assert "Недопустимый адрес" in capsys.readouterr().err


def test_cache_is_written_unless_disabled(env, capsys):
    assert env.run("portfolio", "-a", "1") == 0
    capsys.readouterr()
    cached = list((env.home / "cache").iterdir())
    assert len(cached) == 1 and "SBER" in cached[0].read_text(encoding="utf-8")
    lookups = len([1 for method, _, _ in env.fake.calls if method == "GetInstrumentBy"])
    assert env.run("portfolio", "-a", "1") == 0
    capsys.readouterr()
    assert len([1 for method, _, _ in env.fake.calls if method == "GetInstrumentBy"]) == lookups
    assert env.run("portfolio", "-a", "1", "--no-cache") == 0
    capsys.readouterr()
    assert len([1 for method, _, _ in env.fake.calls if method == "GetInstrumentBy"]) == lookups + 5


_SGR = re.compile(r"\x1b\[(\d+(?:;\d+)*)m")
_MILLISECONDS = re.compile(r"\d+ мс")  # `ti doctor` times its own request: the two runs never agree to a millisecond


@pytest.mark.parametrize(
    "argv",
    [
        ("accounts",),
        ("portfolio", "-a", "1"),
        ("pnl", "-a", "1"),
        ("pnl", "-a", "1", "--sort", "ticker", "--asc"),
        ("chart", "SBER", "--ma", "20,50", "--volume"),
        ("chart", "SBER", "-s", "candles", "-p", "3M"),
        ("quote", "SBER", "LKOH"),
        ("find", "газ"),
        ("doctor",),
        ("icons",),
    ],
)
def test_colored_output_is_well_formed_and_changes_nothing_but_color(env, capsys, argv):
    assert env.run(*argv) == 0
    plain = capsys.readouterr().out
    assert env.run(*argv, "--color", "always") == 0
    colored = capsys.readouterr().out
    assert "\x1b[" not in plain and "\x1b[" in colored
    # colors never shift a column (and the request's own timing is not a difference)
    assert _MILLISECONDS.sub("N мс", _SGR.sub("", colored)) == _MILLISECONDS.sub("N мс", plain)
    for line in colored.splitlines():
        assert "\x1b[" not in _SGR.sub("", line), line  # no malformed or non-SGR escapes
        codes = _SGR.findall(line)
        assert not codes or codes[-1] == "0", line  # nothing leaks into the next line


def test_wrap_rejects_style_strings():
    with pytest.raises(TypeError):
        Palette(True).wrap("x", "\x1b[32m")
    assert Palette(True).paint("x", "\x1b[32m") == "\x1b[32mx\x1b[0m"


def test_damaged_config_file_is_reported_not_crashed(env, capsys):
    env.config.parent.mkdir(parents=True, exist_ok=True)
    env.config.write_text("{not json", encoding="utf-8")
    assert env.run("accounts") == 1
    err = capsys.readouterr().err
    assert "Не удалось прочитать конфигурацию" in err and "Traceback" not in err


def test_broken_pipe_is_not_an_error(env, capsys, monkeypatch):
    import io

    class Closed(io.StringIO):
        def write(self, text: str) -> int:
            raise BrokenPipeError

    monkeypatch.setattr("sys.stdout", Closed())
    assert env.run("accounts") == 0


def test_output_is_flushed_before_the_program_returns(env, capsys, monkeypatch):
    """A closed pipe must surface inside ``main``, where it is handled: what stays buffered in stdout would only
    fail at the interpreter's exit, as "Exception ignored on flushing sys.stdout" and exit code 120."""

    class Counting(io.StringIO):
        flushes = 0

        def flush(self) -> None:
            self.flushes += 1
            super().flush()

    stream = Counting()
    monkeypatch.setattr("sys.stdout", stream)
    assert env.run("accounts") == 0
    assert stream.flushes, "the program returned with its output still buffered"


def test_a_reader_that_leaves_early_leaves_no_trace_in_a_real_process(env):
    """`ti chart --json | head`: the reader closes the pipe after the first line of a large output."""

    command = [
        sys.executable,
        "-m",
        "tinvest_cli",
        "chart",
        "SBER",
        "-p",
        "3m",
        "-i",
        "15m",
        "--json",
        "--base-url",
        env.url,
    ]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # inherits the fake's env
    process.stdout.readline()
    process.stdout.close()  # the reader is gone
    assert process.wait(timeout=60) == 0
    assert process.stderr.read() == b""
