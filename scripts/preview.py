"""Render every command on fake API data: a quick look at the output without a token.

uv run python scripts/preview.py            # plain text
uv run python scripts/preview.py --color    # with ANSI colors
COLUMNS=100 uv run python scripts/preview.py only chart
"""

import argparse
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # the project root, for `tests`

from tests import data  # noqa: E402
from tests.fake import FakeApi, serve  # noqa: E402
from tinvest_cli import custom, tui  # noqa: E402
from tinvest_cli.ansi import Palette  # noqa: E402
from tinvest_cli.api import TinkoffClient  # noqa: E402
from tinvest_cli.cache import InstrumentCache  # noqa: E402
from tinvest_cli.cli import main  # noqa: E402
from tinvest_cli.service import TinkoffService  # noqa: E402
from tinvest_cli.values import UTC, dec, parse_ts, quantize  # noqa: E402

SCREEN = "screen"  # a marker in SHOWCASE: the frames of `ti` itself, not a one-shot command
GOLD = {
    "cash": {"RUB": "421.91"},
    "positions": [
        {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"},
        {"symbol": "GLDRUB_TOM", "qty": "1", "price": "9706"},
    ],
}
SHOWCASE = [
    ("ЭКРАН: ti без аргументов — вкладки Портфель, Котировки и Структура", SCREEN),
    ("ПОРТФЕЛЬ", [["portfolio", "-a", "1"]]),
    ("ДОХОДНОСТЬ", [["pnl", "-a", "1"]]),
    (
        "СВОЙ ПОРТФЕЛЬ И ВСЁ ВМЕСТЕ",
        [
            ["custom", "add", "gold", "GLDRUB_TOM@9736,9706", "--cash", "RUB=421.91"],
            ["portfolio", "-a", "gold"],
            ["pnl", "-a", "gold"],
            ["portfolio", "-a", "all"],
        ],
    ),
    ("ГРАФИК: линия, год, MA20/MA50, объём", [["chart", "SBER", "--ma", "20,50", "--volume"]]),
    ("ГРАФИК: свечи, 3 месяца", [["chart", "SBER", "-s", "candles", "-p", "3M"]]),
    ("ГРАФИК: линия, 5 дней, 15 минут", [["chart", "SBER", "-p", "5d", "-i", "15m"]]),
    ("СЧЕТА, КОТИРОВКИ, ПОИСК", [["accounts"], ["quote", "SBER", "LKOH", "AAPL"], ["find", "газ"]]),
    ("ИКОНКИ АКТИВОВ", [["icons"]]),
    ("ДИАГНОСТИКА", [["doctor"]]),
]


def run(argv: list[str], base_url: str) -> None:
    print(f"$ ti {' '.join(argv)}")
    code = main([*argv, "--base-url", base_url])  # the options go last: `ti custom add` takes them after the action
    print(f"[exit {code}]\n")


def at_level(candles: list[dict], price) -> list[dict]:
    """The same price path moved to another level, in kopecks: its last candle closes on ``price``."""
    now = datetime.now(UTC)
    last = next(candle for candle in reversed(candles) if parse_ts(candle["time"]) <= now)
    factor = dec(price) / dec(last["close"])
    return [
        {
            **candle,
            **{key: data.quote(quantize(dec(candle[key]) * factor, 2)) for key in ("open", "high", "low", "close")},
        }
        for candle in candles
    ]


def show_screen(fake: FakeApi, base_url: str, cache: str, *, color: bool) -> None:
    """What `ti` draws on the same data: the portfolio tab, Tab to the quotes, a chart, then the structure tab."""
    print("$ ti")
    # the frames show a portfolio of the user's own next to the broker's accounts; it is gone afterwards, so
    # that the showcase below starts from its own
    created = custom.find("gold") is None
    if created:
        custom.save(custom.parse("gold", GOLD))
    # the chart opened is Sberbank's. The fake API knows one price path, 33–67 rubles, for every instrument, so
    # it is moved to Sberbank's level: the chart closes on the price the tabs show, and the price paid is inside it
    quoted = next(price for price in fake.last_prices if price["figi"] == data.SBER["figi"])
    whole, fake.candles = fake.candles, at_level(fake.candles, quoted["price"])
    try:
        with TinkoffClient("t.good", base_url=base_url) as client:
            service = TinkoffService(client, InstrumentCache(Path(cache) / "instruments.json"))
            terminal = tui.Scripted(["tab", "down", "down", "enter"], size=(100, 24))  # the quotes: down to Sberbank
            tui.run(service, terminal, pal=Palette(color))
            structure = tui.Scripted(["3"], size=(100, 24))  # the third tab: everything held, cut into classes
            tui.run(service, structure, pal=Palette(color))
    finally:
        fake.candles = whole
        if created:
            custom.delete("gold")
    portfolio, quotes, chart = terminal.frames[0], terminal.frames[1], terminal.frames[5]
    for title, frame in (
        ("вкладка 1", portfolio),
        ("вкладка 2, после Tab", quotes),
        ("↓ ↓ и Enter: график Сбербанка", chart),
        ("вкладка 3, структура", structure.frames[1]),
    ):
        rows = [line.rstrip() for line in frame]
        while rows and not rows[-2].strip():  # the empty rows above the status line go, the status line stays
            del rows[-2]
        print(f"[{title}]\n" + "\n".join(rows) + "\n")


def main_preview() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--color", action="store_true")
    parser.add_argument("only", nargs="*")
    args = parser.parse_args()
    for name in ("TINVEST_ACCOUNT", "NO_COLOR"):
        os.environ.pop(name, None)
    common = ["--color", "always"] if args.color else []
    fake = FakeApi()
    with serve(fake) as base_url, tempfile.TemporaryDirectory() as scratch:
        # a throw-away home: the token comes from the environment, and the own portfolio is written next to it
        os.environ.update(
            {
                "TINVEST_CONFIG_DIR": f"{scratch}/config",
                "TINVEST_CACHE_DIR": f"{scratch}/cache",
                "TINVEST_TOKEN": "t.good",
            }
        )
        for title, commands in SHOWCASE:
            if args.only and not any(word in title.lower() for word in args.only):
                continue
            print("=" * 100)
            print(title)
            print("=" * 100)
            if commands == SCREEN:
                show_screen(fake, base_url, scratch, color=args.color)
                continue
            for argv in commands:
                run([*argv, *common], base_url)
    return 0


if __name__ == "__main__":
    sys.exit(main_preview())
