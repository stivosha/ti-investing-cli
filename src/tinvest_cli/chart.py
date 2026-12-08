from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal

from .ansi import BOLD, DIM, RESET, Palette
from .api import Interval
from .errors import CliError
from .format import fmt_compact, fmt_num, price_decimals
from .models import Candle
from .values import MSK, quantize

# Braille dots per character cell: two columns x four rows, [dy][dx]
_BRAILLE = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))
_CANDLE_PX = 4  # dot columns per candle: two for the wick, a four-column body
_VOL_ROWS = 4

STYLES = ("line", "candles")


def floor_of(candles: Sequence[Candle]) -> Decimal:
    """The lowest low of the candles. A zero low is bad data, not a price: it must not flatten the chart.

    The whole history of gold has such weeks in 2019 and 2020: one deal at zero inside an ordinary week.
    """
    lows = [candle.low for candle in candles if candle.low > 0]
    return min(lows) if lows else min((candle.low for candle in candles), default=Decimal(0))


class Canvas:
    """Dot grid rendered as Braille characters, with one ANSI style per character cell."""

    def __init__(self, cols: int, rows: int) -> None:
        self.cols = max(1, cols)
        self.rows = max(1, rows)
        self._bits = [[0] * self.cols for _ in range(self.rows)]
        self._styles = [[""] * self.cols for _ in range(self.rows)]

    @property
    def width_px(self) -> int:
        return self.cols * 2

    @property
    def height_px(self) -> int:
        return self.rows * 4

    def set(self, x: int, y: int, style: str = "") -> None:
        if 0 <= x < self.width_px and 0 <= y < self.height_px:
            cx, cy = x // 2, y // 4
            self._bits[cy][cx] |= _BRAILLE[y % 4][x % 2]
            if style:
                self._styles[cy][cx] = style

    def get(self, x: int, y: int) -> bool:
        return (
            0 <= x < self.width_px
            and 0 <= y < self.height_px
            and bool(self._bits[y // 4][x // 2] & _BRAILLE[y % 4][x % 2])
        )

    def vline(self, x: int, y0: int, y1: int, style: str = "") -> None:
        for y in range(min(y0, y1), max(y0, y1) + 1):
            self.set(x, y, style)

    def line(self, x0: int, y0: int, x1: int, y1: int, style: str = "") -> None:
        """Bresenham; y grows downwards like the screen."""
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        error = dx + dy
        while True:
            self.set(x0, y0, style)
            if x0 == x1 and y0 == y1:
                return
            e2 = 2 * error
            if e2 >= dy:
                error += dy
                x0 += sx
            if e2 <= dx:
                error += dx
                y0 += sy

    def dotted_row(self, y: int, style: str = "") -> None:
        for x in range(0, self.width_px, 2):
            self.set(x, y, style)

    def text(self) -> list[str]:
        rows = []
        for bits, styles in zip(self._bits, self._styles, strict=True):
            parts: list[str] = []
            current = ""
            for bit, style in zip(bits, styles, strict=True):
                if style != current:
                    if current:
                        parts.append(RESET)
                    if style:
                        parts.append(style)
                    current = style
                parts.append(chr(0x2800 + bit))
            if current:
                parts.append(RESET)
            rows.append("".join(parts))
        return rows


def bucketize(candles: Sequence[Candle], count: int) -> tuple[list[Candle], list[int]]:
    """Merge candles into at most ``count`` OHLC buckets; also returns each bucket's last source index."""
    total = len(candles)
    if total <= count:
        return list(candles), list(range(total))
    bounds = [i * total // count for i in range(count + 1)]
    merged: list[Candle] = []
    lasts: list[int] = []
    for first, last in zip(bounds, bounds[1:], strict=False):
        if first == last:
            continue
        part = candles[first:last]
        merged.append(
            Candle(
                time=part[0].time,
                open=part[0].open,
                high=max(candle.high for candle in part),
                low=min(candle.low for candle in part),
                close=part[-1].close,
                volume=sum((candle.volume for candle in part), Decimal(0)),
                complete=part[-1].complete,
            )
        )
        lasts.append(last - 1)
    return merged, lasts


def moving_average(candles: Sequence[Candle], period: int) -> list[Decimal | None]:
    """Simple MA of closes; None until ``period`` candles have accumulated."""
    result: list[Decimal | None] = [None] * len(candles)
    if period < 1 or len(candles) < period:
        return result
    closes = [candle.close for candle in candles]
    total = sum(closes[:period])
    result[period - 1] = total / period
    for index in range(period, len(closes)):
        total += closes[index] - closes[index - period]
        result[index] = total / period
    return result


def nice_ticks(low: float, high: float, target: int) -> tuple[list[Decimal], int]:
    """Evenly spaced ``1/2/2.5/5 × 10^k`` price levels for the axis, with the decimals to print them."""
    span = high - low
    if not math.isfinite(span) or span <= 0:
        span = 1.0
    raw = span / max(1, target)
    magnitude = 10.0 ** math.floor(math.log10(raw))
    step = next((m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw * 0.999), 10 * magnitude)
    decimals = next(d for d in range(10) if abs(round(step, d) - step) <= 1e-9 * step)
    step_d = Decimal(repr(step)).quantize(Decimal(1).scaleb(-decimals))
    current = (Decimal(repr(low)) / step_d).to_integral_value(rounding=ROUND_CEILING) * step_d
    top = Decimal(repr(high))
    ticks: list[Decimal] = []
    while current <= top and len(ticks) < 50:
        ticks.append(quantize(current, decimals))
        current += step_d
    return ticks, decimals


def _time_label(local: datetime, interval: Interval, span: timedelta) -> tuple[str, bool]:
    """Axis label for a moment in Moscow time, and whether the chart must still anchor it to a year.

    Labels are five characters. Time-of-day labels need no year: the header carries the date.
    """
    if interval.delta < timedelta(days=1) and span <= timedelta(days=2):
        return local.strftime("%H:%M"), True
    if span <= timedelta(days=400):
        return local.strftime("%d.%m"), False
    return local.strftime("%m.%y"), True


def _place_labels(
    times: Sequence[datetime], cols: Sequence[int], width: int, interval: Interval
) -> list[tuple[int, int, str]]:
    """Evenly spread time labels under the axis: (tick column, label start column, label), never overlapping.

    The first label of every year carries the year, so a long chart never loses its time anchor; an intraday
    chart that reaches across midnight does the same with the day.
    """
    count = len(times)
    if count == 0 or width < 12:
        return []
    wanted = max(2, min(7, width // 11))
    indexes = sorted({round(k * (count - 1) / (wanted - 1)) for k in range(wanted)})
    span = times[-1] - times[0]
    # hours alone do not say which day it was once the chart reaches across midnight
    dated = interval.delta < timedelta(days=1) and times[0].astimezone(MSK).date() != times[-1].astimezone(MSK).date()
    labels: list[tuple[int, str]] = []
    previous_key: tuple[str, date] | None = None
    previous_year: int | None = None
    previous_day: date | None = None
    for number, index in enumerate(indexes):
        local = times[index].astimezone(MSK)
        base, has_year = _time_label(local, interval, span)
        day = local.date()
        if (base, day) == previous_key:
            continue  # a gap between sessions landed two ticks on one moment
        year = "" if has_year or local.year == previous_year else f".{local.year % 100:02d}"
        if ":" in base and dated and (number == 0 or day != previous_day):
            label = f"{local:%d.%m} {base}"  # the day is named where it starts; the header carries the year
        else:
            label = base + year
        previous_key, previous_year, previous_day = (base, day), local.year, day
        labels.append((index, label))

    placed: list[tuple[int, int, str]] = []
    limit = width  # the next label, further left, must end before this column
    for index, label in reversed(labels):
        start = min(max(cols[index] - len(label) // 2, 0), limit - len(label))
        if start < 0:
            continue  # no room left for this one
        placed.append((min(cols[index], width - 1), start, label))
        limit = start - 2
    placed.reverse()
    return placed


def _draw_candle(canvas: Canvas, left: int, candle: Candle, ys: dict[str, int], style: str) -> None:
    top = min(ys["open"], ys["close"], ys["high"])  # y grows downwards: top is the highest price
    bottom = max(ys["open"], ys["close"], ys["low"])
    for x in (left + 1, left + 2):  # wick above and below the body, never through it
        canvas.vline(x, ys["high"], top - 1, style)
        canvas.vline(x, bottom + 1, ys["low"], style)
    for y in range(top, bottom + 1):
        # a falling candle is drawn hollow so the two directions differ without color too
        hollow = not candle.up and top != bottom and y not in (top, bottom)
        for x in range(left, left + _CANDLE_PX):
            if not hollow or x in (left, left + 3):
                canvas.set(x, y, style)


def price_bounds(
    candles: Sequence[Candle],
    averages: Sequence[Sequence[Decimal | None]] = (),
    take_in: Decimal | None = None,
) -> tuple[Decimal, Decimal]:
    """The prices between which the plot is scaled: everything drawn, and a margin of four percent.

    ``take_in`` is a price that should be seen, the average price paid. The plot grows to take it in, so long as
    the candles keep at least half of the height; further away it is named in the heading and not drawn.
    """
    lows = [floor_of(candles)]
    highs = [candle.high for candle in candles]
    for values in averages:
        defined = [value for value in values if value is not None]
        if defined:
            lows.append(min(defined))
            highs.append(max(defined))
    low, high = min(lows), max(highs)
    if low == high:
        low, high = low - 1, high + 1
    padding = (high - low) * Decimal("0.04")
    low, high = low - padding, high + padding
    span = high - low
    if take_in is not None and take_in > 0:
        if low - span <= take_in < low:
            low = take_in
        elif high < take_in <= high + span:
            high = take_in
    return low, high


def render_chart(
    candles: Sequence[Candle],
    *,
    since: datetime,
    interval: Interval,
    width: int,
    height: int,
    style: str,
    mas: Sequence[tuple[int, list[Decimal | None]]] = (),
    volume: bool = False,
    average: Decimal | None = None,
    pal: Palette,
) -> list[str]:
    """Plot area as text lines: price axis, grid, series, optional volume and the time axis.

    ``candles`` may start before ``since`` (moving-average warm-up); only ``since`` onward is drawn.
    ``mas`` values are aligned with ``candles``. ``average`` is the price that was paid for the instrument: a
    dashed line with its price on the axis.
    """
    offset = next((i for i, candle in enumerate(candles) if candle.time >= since), len(candles))
    if offset == len(candles):
        offset = 0  # nothing inside the window: fall back to whatever was returned
    shown = list(candles[offset:])
    if not shown:
        raise CliError("За этот период нет свечей", hint="Увеличьте период: --period 6M или --period all")

    rows = max(6, height - (_VOL_ROWS + 1 if volume else 0))
    ma_series = [(period, values[offset:]) for period, values in mas]

    low, high = price_bounds(shown, [values for _, values in ma_series], average)
    low_f, high_f = float(low), float(high)

    ticks, tick_decimals = nice_ticks(low_f, high_f, max(3, min(6, rows // 4)))
    decimals = max(tick_decimals, price_decimals(shown[-1].close))
    last_label = " " + fmt_num(shown[-1].close, decimals)
    # what was paid keeps its own digits: a blended average is finer than a quote, and must not be rounded away
    paid, paid_label = pal.average, ""
    if average is not None and average > 0:
        paid_label = fmt_num(average, max(decimals, price_decimals(average)))
    label_width = max(len(fmt_num(tick, decimals)) for tick in ticks)
    label_width = max(label_width, len(paid_label))
    axis_width = label_width + 2
    plot_width = width - axis_width - len(last_label)
    if plot_width < 24:
        raise CliError(
            f"Для графика нужно хотя бы {axis_width + 25 + len(last_label)} колонок, доступно {width}",
            hint="Расширьте окно терминала или задайте --width",
        )

    canvas = Canvas(plot_width, rows)
    width_px = canvas.width_px

    def y_of(price) -> int:
        return min(
            canvas.height_px - 1, max(0, round((high_f - float(price)) / (high_f - low_f) * (canvas.height_px - 1)))
        )

    for tick in ticks:
        canvas.dotted_row(y_of(tick), pal.dim)

    paid_row = y_of(average) // 4 if average is not None and low <= average <= high else None
    if paid_row is not None:
        for x in range(0, width_px, 4):  # a dash of two dot columns and a gap of two, apart from the dotted grid
            canvas.set(x, y_of(average), paid)
            canvas.set(x + 1, y_of(average), paid)

    if style == "candles":
        # a candle takes four dot columns and always keeps at least one free column next to it
        room = max(1, width_px // (_CANDLE_PX + 1))
        view, lasts = bucketize(shown, room)
        cell = width_px / len(view)
        xs = [math.floor(i * cell) + max(0, int((cell - _CANDLE_PX) // 2)) for i in range(len(view))]
        for left, candle in zip(xs, view, strict=True):
            ys = {name: y_of(getattr(candle, name)) for name in ("open", "high", "low", "close")}
            _draw_candle(canvas, left, candle, ys, pal.green if candle.up else pal.red)
        xs = [left + 2 for left in xs]
    else:
        view, lasts = bucketize(shown, width_px)
        count = len(view)
        xs = [round(i * (width_px - 1) / (count - 1)) if count > 1 else 0 for i in range(count)]
        ys = [y_of(candle.close) for candle in view]
        for x0, y0, x1, y1 in zip(xs, ys, xs[1:], ys[1:], strict=False):
            canvas.line(x0, y0, x1, y1, pal.line)
        for x, y in zip(xs, ys, strict=True):
            canvas.set(x, y, pal.line)

    ma_colors = (pal.yellow, pal.magenta, pal.cyan)
    for index, (_, values) in enumerate(ma_series):
        color = ma_colors[index % len(ma_colors)]
        points = [
            (x, y_of(values[last]))
            for x, last in zip(xs, lasts, strict=True)
            if last < len(values) and values[last] is not None
        ]
        for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False):
            canvas.line(x0, y0, x1, y1, color)
        for x, y in points:
            canvas.set(x, y, color)

    tick_labels: dict[int, str] = {}
    for tick in ticks:
        tick_labels.setdefault(y_of(tick) // 4, fmt_num(tick, decimals))
    last_row = y_of(shown[-1].close) // 4
    out: list[str] = []
    for row, text in enumerate(canvas.text()):
        if row == paid_row:  # the price paid takes the place of a tick that fell on the same row
            axis = pal.paint(paid_label.rjust(label_width) + " ", paid) + pal.paint("┤", paid)
        elif row in tick_labels:
            axis = pal.wrap(tick_labels[row].rjust(label_width) + " ", DIM) + pal.wrap("┤", DIM)
        else:
            axis = " " * (label_width + 1) + pal.wrap("│", DIM)
        if row != last_row:
            text = text.rstrip("\u2800")  # empty cells at the end of a row would only litter copy-paste
        out.append(axis + text + (pal.wrap(last_label, BOLD) if row == last_row else ""))

    if volume:
        peak = max((candle.volume for candle in view), default=Decimal(0))
        levels = [0 if not peak else round(float(candle.volume / peak) * 8) for candle in view]
        out.append(" " * axis_width + pal.wrap(f"объём · макс. {fmt_compact(peak)}", DIM))
        for row in range(_VOL_ROWS):
            chars = []
            for col in range(plot_width):
                level = min(max(levels[col * len(view) // plot_width] - row * 2, 0), 2)
                chars.append(" " if level == 0 else "▄" if level == 1 else "█")
            out.append(" " * axis_width + pal.wrap("".join(chars).rstrip(), DIM))

    placed = _place_labels([candle.time for candle in view], [x // 2 for x in xs], plot_width, interval)
    marks = {tick for tick, _, _ in placed}
    out.append(
        " " * axis_width + pal.wrap("└" + "".join("┴" if col in marks else "─" for col in range(plot_width)), DIM)
    )
    line = [" "] * plot_width
    for _, start, label in placed:
        line[start : start + len(label)] = list(label)
    out.append(" " * axis_width + "".join(line).rstrip())
    return out
