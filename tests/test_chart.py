import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tinvest_cli.ansi import RESET, Palette
from tinvest_cli.api import INTERVALS
from tinvest_cli.chart import (
    _BRAILLE,
    Canvas,
    bucketize,
    floor_of,
    moving_average,
    nice_ticks,
    price_bounds,
    render_chart,
)
from tinvest_cli.errors import CliError
from tinvest_cli.format import NBSP, dwidth
from tinvest_cli.models import Candle, Instrument
from tinvest_cli.service import Chart
from tinvest_cli.views import draw_chart

T0 = datetime(2026, 1, 1, 7, tzinfo=timezone.utc)  # 10:00 in Moscow
DAY = INTERVALS["1d"]


def candle(
    index: int,
    close,
    *,
    open_=None,
    high=None,
    low=None,
    volume=1,
    start=T0,
    step=timedelta(days=1),
) -> Candle:
    price = lambda value: Decimal(str(value))  # noqa: E731
    return Candle(
        time=start + step * index,
        open=price(open_ if open_ is not None else close),
        high=price(high if high is not None else close),
        low=price(low if low is not None else close),
        close=price(close),
        volume=Decimal(volume),
        complete=True,
    )


def series(closes) -> list[Candle]:
    return [candle(index, close) for index, close in enumerate(closes)]


def render(candles, **options) -> list[str]:
    settings = {
        "since": candles[0].time if candles else T0,
        "interval": DAY,
        "width": 100,
        "height": 16,
        "style": "line",
        "pal": Palette(False),
    }
    settings.update(options)
    return render_chart(candles, **settings)


def test_canvas_maps_dots_to_braille():
    canvas = Canvas(1, 1)
    assert canvas.text() == ["\u2800"]  # an empty cell
    canvas.set(0, 0)  # dot 1
    canvas.set(1, 3)  # dot 8
    assert canvas.text() == ["\u2881"]  # U+2800 + bits 0x01 | 0x80
    for x, y in ((1, 0), (0, 1), (0, 2), (1, 1), (1, 2), (0, 3)):
        canvas.set(x, y)
    assert canvas.text() == ["⣿"]  # all eight dots


def test_canvas_ignores_points_outside_and_colors_per_cell():
    canvas = Canvas(2, 1)
    canvas.set(-1, 0)
    canvas.set(4, 0)
    canvas.set(0, 4)
    assert canvas.text() == ["\u2800\u2800"]
    green = "\x1b[32m"
    canvas.set(0, 0, green)
    canvas.set(3, 0)
    assert canvas.text() == [f"{green}⠁{RESET}⠈"]  # dot 6: right column of the second cell


def test_canvas_line_draws_both_ends_and_stays_inside():
    canvas = Canvas(3, 2)
    canvas.line(0, 0, 5, 7)
    dots = {(x, y) for y in range(8) for x in range(6) if canvas.get(x, y)}
    assert (0, 0) in dots and (5, 7) in dots and len(dots) == 8  # Bresenham: max(dx, dy) + 1 points


def test_bucketize_merges_ohlc():
    candles = [
        candle(0, 10, open_=9, high=12, low=8, volume=1),
        candle(1, 11, open_=10.5, high=13, low=9.5, volume=2),
        candle(2, 9, open_=11, high=11.5, low=8.5, volume=3),
    ]
    merged, lasts = bucketize(candles, 1)
    assert len(merged) == 1 and lasts == [2]
    only = merged[0]
    assert (only.open, only.close, only.high, only.low, only.volume) == (9, 9, 13, 8, 6)
    assert only.time == candles[0].time
    assert bucketize(candles, 5) == (candles, [0, 1, 2])
    assert bucketize(candles, 2)[1] == [0, 2]  # 0 | 1 2


def test_moving_average():
    values = moving_average(series([1, 2, 3, 4, 5]), 3)
    assert values == [None, None, Decimal(2), Decimal(3), Decimal(4)]
    assert moving_average(series([1, 2]), 3) == [None, None]
    assert moving_average(series([1, 2, 3]), 0) == [None, None, None]


def test_nice_ticks():
    ticks, decimals = nice_ticks(294.2, 312.9, 5)
    assert decimals == 0 and ticks == [295, 300, 305, 310]
    assert all(b - a == Decimal(5) for a, b in zip(ticks, ticks[1:], strict=False))
    ticks, decimals = nice_ticks(0.00412, 0.00503, 4)
    assert decimals == 5 and ticks[0] == Decimal("0.00425") and ticks[-1] <= Decimal("0.00503")
    assert len(nice_ticks(5, 5, 5)[0]) == 1


def test_line_chart_fits_the_width_and_has_no_escapes_without_color():
    lines = render(series([100 + (index % 7) * 3 + index * 0.1 for index in range(120)]))
    assert len(lines) == 18  # 16 rows of plot, then the time axis and its labels
    assert "\x1b" not in "\n".join(lines)
    assert max(dwidth(line) for line in lines) == 100
    assert "МСК" not in "\n".join(lines)  # the time zone is named in the header instead
    assert any(line.rstrip().endswith("111,90") for line in lines)  # the last close on the right


def test_line_color():
    lines = render(series(range(100, 140)), pal=Palette(True))
    assert "\x1b[37;1m" in "\n".join(lines) and RESET in "\n".join(lines)


def test_candles_are_green_filled_up_and_red_hollow_down():
    candles = [candle(0, 10, open_=9, high=11, low=8), candle(1, 8, open_=11, high=12, low=7)]
    body = "\n".join(render(candles, style="candles", width=60))
    assert "⣿⣿" in body  # a rising candle is filled
    assert "⡇⢸" in body  # a falling candle is a hollow outline, and its wick does not fill it
    colored = "\n".join(render(candles, style="candles", width=60, pal=Palette(True)))
    assert "\x1b[32;1m" in colored and "\x1b[31;1m" in colored


def test_candle_chart_compresses_long_series_and_draws_doji():
    lines = render(series(range(100, 400)), style="candles", width=80)
    assert len(lines) == 18 and "\x1b" not in "\n".join(lines)
    assert max(dwidth(line) for line in lines) == 80
    doji = render([candle(0, 10, open_=10), candle(1, 10, open_=10)], style="candles", width=60)
    assert len(doji) == 18


def test_moving_averages_are_drawn_in_their_own_colors():
    candles = series([100 + (index % 5) for index in range(80)])
    averages = [(20, moving_average(candles, 20)), (50, moving_average(candles, 50))]
    text = "\n".join(render(candles, mas=averages, pal=Palette(True)))
    assert "\x1b[33m" in text and "\x1b[35m" in text  # first MA yellow, second magenta


def test_volume_panel_shares_the_height_with_the_plot():
    candles = [candle(index, 100 + index, volume=(index % 5 + 1) * 10**6) for index in range(40)]
    plain = render(candles)
    lines = render(candles, volume=True)
    assert len(lines) == len(plain) == 18  # the same overall height: five rows move from plot to volume
    assert lines[11].strip() == f"объём · макс. 5,0{NBSP}млн"
    assert all("█" in line or "▄" in line for line in lines[12:16])
    assert "█" not in "\n".join(plain) and max(dwidth(line) for line in lines) == 100


def test_the_plot_takes_in_what_was_paid_so_long_as_the_candles_keep_half_the_height():
    candles = series(range(100, 111))  # a line from 100 to 110: with the margin, the plot is scaled 99.60 … 110.40
    plain = (Decimal("99.60"), Decimal("110.40"))
    assert price_bounds(candles) == plain
    assert price_bounds(candles, take_in=Decimal("107.5")) == plain  # inside already
    assert price_bounds(candles, take_in=Decimal("120")) == (Decimal("99.60"), Decimal("120"))  # above, within a span
    assert price_bounds(candles, take_in=Decimal("99")) == (Decimal("99"), Decimal("110.40"))  # below, as near
    # further than one span away the line would squash the candles to less than half the height: it stays out
    assert price_bounds(candles, take_in=Decimal("121.5")) == plain
    assert price_bounds(candles, take_in=Decimal("88")) == plain
    assert price_bounds(candles, take_in=Decimal(0)) == plain  # no price at all is nothing to take in


def test_the_price_paid_is_a_dashed_line_with_its_price_on_the_axis():
    candles = series(range(100, 111))  # the line of these candles stays at the bottom of the plot
    plain = render(candles, average=Decimal("118"))  # above the candles, near enough to be taken in: the top row
    assert plain[0].startswith("118,00 ┤")
    dashes = plain[0][len("118,00 ┤") :]
    assert set(dashes[0::2]) == {"⠉"} and set(dashes[1::2]) <= {"\u2800"}  # a dash of two dot columns, a gap of two
    assert max(dwidth(line) for line in plain) == 100  # the axis grew by the longer label, the plot gave way
    colored = render(candles, average=Decimal("118"), pal=Palette(True))
    assert colored[0].startswith(
        f"\x1b[32;1m118,00 {RESET}\x1b[32;1m┤{RESET}\x1b[32;1m⠉{RESET}"
    )  # green, like the line

    inside = render(candles, average=Decimal("107.505"))  # a blended average is finer than a quote: no digit is lost
    row = next(line for line in inside if line.startswith("107,505 ┤"))
    assert row.startswith("107,505 ┤⠒⠀⠒⠀⠒") and row.endswith("⠒")  # the price line crosses it, the dashes go on
    assert any(line.strip().startswith("105,00 ┤") for line in inside)  # a tick on a row of its own keeps its label


def test_a_price_paid_far_from_the_candles_is_not_drawn():
    candles = series(range(100, 111))
    for far in (Decimal("150"), Decimal(0), None):
        assert render(candles, average=far) == render(candles)


def test_since_limits_the_drawn_range():
    candles = series(range(100, 160))
    full, part = render(candles), render(candles, since=candles[30].time)
    assert len(full) == len(part) == 18 and full != part


def test_time_axis_labels():
    # candles in these tests are one calendar day apart, starting from 1 Jan 2026; labels are Moscow time
    def axis(count):
        return render(series(range(100, 100 + count)), width=120)[-1].split()

    # 400 days (up to 4 Feb 2027): day.month labels, and the first label of each year names the year
    assert axis(400) == ["01.01.26", "08.03", "14.05", "18.07", "22.09", "28.11", "03.02.27"]
    # 500 days (up to 15 May 2027): month.year labels, the year is not appended a second time
    assert axis(500) == ["01.26", "03.26", "06.26", "09.26", "11.26", "02.27", "05.27"]
    assert axis(40) == ["01.01.26", "07.01", "14.01", "21.01", "27.01", "02.02", "09.02"]

    step = timedelta(minutes=15)
    intraday = [candle(index, 100 + index, step=step) for index in range(40)]  # 07:00..16:45 UTC
    labels = render(intraday, interval=INTERVALS["15m"])[-1].split()
    assert labels == ["10:00", "11:30", "13:15", "15:00", "16:30", "18:00", "19:45"]  # Moscow time, no year appended
    # five trading sessions of 40 quarter-hour candles: more than two days, so the axis shows dates
    week = [
        candle(slot, 100 + slot, step=step, start=T0 + timedelta(days=day)) for day in range(5) for slot in range(40)
    ]
    labels = render(week, interval=INTERVALS["15m"])[-1].split()
    assert labels == ["01.01.26", "02.01", "03.01", "04.01", "05.01"]  # one label per date, the first names the year


def test_gapped_intraday_data_gets_date_and_time_labels():
    # three daily candles asked for a 15-minute interval: every tick would read "10:00"
    candles = [candle(index, close, step=timedelta(days=1)) for index, close in enumerate(range(100, 103))]
    axis = render(candles, interval=INTERVALS["15m"], width=120)[-1]
    assert axis.split() == ["01.01", "10:00", "02.01", "10:00", "03.01", "10:00"]


def test_intraday_axis_names_the_day_once_the_chart_crosses_midnight():
    # five-minute candles from 20:00 to 02:00 Moscow time: hours alone would not say which night it was
    evening = datetime(2026, 3, 6, 17, tzinfo=timezone.utc)  # 20:00 MSK
    night = [candle(index, 100 + index, step=timedelta(minutes=5), start=evening) for index in range(73)]
    labels = render(night, interval=INTERVALS["5m"], width=120)[-1].split()
    assert labels == ["06.03", "20:00", "21:00", "22:00", "23:00", "07.03", "00:00", "01:00", "02:00"]
    # a single session stays plain hours: the header already carries its date
    session = [candle(index, 100 + index, step=timedelta(minutes=15)) for index in range(36)]  # 10:00–18:45 MSK
    assert render(session, interval=INTERVALS["15m"], width=120)[-1].split() == [
        "10:00",
        "11:30",
        "13:00",
        "14:30",
        "15:45",
        "17:15",
        "18:45",
    ]


def test_candles_keep_a_free_column_between_them():
    """Neighbouring bodies never grow together into one block, however long the series."""
    flat = [candle(index, 100.3) for index in range(60)]  # off the grid rows, so only candle bodies are dotted
    dots: dict[int, list[int]] = {}
    for y, line in enumerate(render(flat, style="candles", width=120)):
        for x, char in enumerate(line):
            bits = ord(char) - 0x2800
            if not 0 <= bits < 0x100:
                continue
            for dy, (left, right) in enumerate(_BRAILLE):
                for dx, bit in ((0, left), (1, right)):
                    if bits & bit:
                        dots.setdefault(4 * y + dy, []).append(2 * x + dx)
    bodies = sorted(max(dots.values(), key=len))
    runs = [[bodies[0]]]
    for column in bodies[1:]:
        if column == runs[-1][-1] + 1:
            runs[-1].append(column)
        else:
            runs.append([column])
    assert 20 <= len(runs) <= 60  # a series too long for the width is merged, never drawn overlapping
    assert {len(run) for run in runs} == {4}  # four dot columns each, free space in between


def test_degenerate_inputs():
    with pytest.raises(CliError):
        render([])
    single = "\n".join(render([candle(0, 42)]))
    assert "42,00" in single
    assert "42,00" in "\n".join(render(series([42] * 30)))
    with pytest.raises(CliError, match="колонок"):
        render(series(range(100, 140)), width=30)


def test_a_zero_low_is_not_a_price():
    bad = series([2400, 2410, 2420, 2430, 2440])
    bad[2] = candle(2, 2420, low=0)  # a week in the whole history of gold: one deal at zero inside an ordinary week
    assert floor_of(bad) == Decimal("2400") and floor_of(series([0, 0])) == 0 and floor_of([]) == 0
    assert all(not line.lstrip().startswith("0,00 ") for line in render(bad))  # the scale does not start at zero
    assert len(render(series([0, 0, 0]))) == len(render(bad))  # zero being all there is does not break it either


def test_the_line_of_what_was_paid_follows_a_bond_into_percent_of_its_nominal():
    """A bond's candles are in percent of its nominal, and what was paid for it is in money: the line goes where the
    candles are, and keeps in the heading the money that was paid."""
    bond = Instrument(
        figi="BBG00BBBBBB1", ticker="SU26207RMFS4", class_code="TQOB", name="ОФЗ 26207", kind="bond", currency="RUB"
    )
    candles = series([Decimal("98.5") + Decimal(number) / 10 for number in range(10)])  # 98,5 → 99,4 percent
    chart = Chart(instrument=bond, candles=candles, since=T0, interval=DAY, unit=Decimal(10))  # one percent is 10 ₽

    def drawn(unit, candles=None) -> str:
        options = {"style": "line", "volume": False, "now": T0 + timedelta(days=20), "note": False}
        return "\n".join(
            draw_chart(
                replace(chart, unit=unit, candles=candles or chart.candles),
                Palette(False),
                100,
                16,
                average=Decimal("992.30"),
                **options,
            )
        )

    shown = drawn(Decimal(10))
    assert f"┄ средняя 992,30{NBSP}₽" in shown and "графика)" not in shown  # what was paid, in money, and it is drawn
    assert re.search(r"^ *99,23 ┤", shown, re.M)  # at 99,23 percent: among the candles, not ten times above them
    assert "закр 99,40%" in shown and "мин 98,50%" in shown and "макс 99,40%" in shown  # a bond is quoted in percent
    assert "(выше графика)" in drawn(None)  # a nominal that did not come: the line is looked for in money, far above
    # quoted to a thousandth of the nominal: the money paid is still in kopecks, not in tenths of them
    fine = drawn(Decimal(10), series([Decimal("99.100"), Decimal("99.196")]))
    assert f"┄ средняя 992,30{NBSP}₽" in fine and "закр 99,196%" in fine
