"""A pie chart of what a portfolio is made of: the share of every class of asset in its worth.

The circle is drawn with Braille dots, as the price charts are: two columns by four rows of dots in a character
cell, which makes the dots square and the circle round. A slice has the colour of its class's icon; where colours
would be one and the same, the slices are parted by gaps instead.
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from .ansi import DIM, Palette
from .chart import Canvas
from .format import cut, dwidth, fmt_money, fmt_pct, pad
from .icons import COLOURS as ICON_COLOURS
from .icons import icon, rgb, seen
from .models import KIND_NAMES, kind_title
from .service import Portfolio
from .views import notes

# The colour of a class in the chart: that of its icon, except for shares and funds. A share's icon carries the
# colour of its issuer, each its own, so the class takes a blue of its own; a fund's would then be too close to it.
COLOURS = {**ICON_COLOURS, "share": "#4f8fdd", "etf": "#27bfa0"}
MAX_ROWS = 20  # how tall the circle may grow, in screen rows: wider than 80 dots it is a picture, not a chart
LEAST_ROWS = 8  # smaller than this next to the legend the circle is a blob: it goes above the legend instead


@dataclass(frozen=True)
class Slice:
    """One class of asset in the portfolio: what it is worth and its share of the whole, in percent."""

    kind: str
    worth: Decimal | None
    share: Decimal | None  # None when a part of the portfolio has no price or no rate: the whole is not known


def slices(pf: Portfolio) -> list[Slice]:
    """Every class the portfolio holds, the biggest first; a class whose worth is unknown comes last."""
    found = []
    for kind in dict.fromkeys(row.kind for row in pf.rows):
        worth = pf.class_total(kind)
        if worth is None or worth:
            found.append(Slice(kind, worth, worth / pf.total * 100 if worth and pf.total else None))
    return sorted(found, key=lambda piece: (piece.worth is None, -(piece.worth or 0)))


def sector_grid(shares: Sequence[float], rows: int) -> list[list[int]]:
    """Which slice every dot of the circle belongs to (-1 outside it): a round grid, ``4 × rows`` dots on a side.

    The slices go clockwise from twelve o'clock in the order given. One narrower than a dot half-way to the rim
    gets a line from the centre out: it is there, and must be seen.
    """
    size = max(4, rows) * 4
    middle = (size - 1) / 2
    edges = [0.0]
    for share in shares:
        edges.append(edges[-1] + share)
    whole = edges[-1] or 1.0
    grid = [[-1] * size for _ in range(size)]
    taken = [0] * len(shares)
    for y in range(size):
        for x in range(size):
            across, down = x - middle, y - middle
            if across**2 + down**2 > middle**2 + 0.25:  # the rim touches the edges of the grid
                continue
            turn = math.atan2(across, -down) % (2 * math.pi) / (2 * math.pi)  # of a full turn, clockwise from twelve
            number = min(len(shares) - 1, bisect.bisect_right(edges, turn * whole + 1e-12) - 1)
            grid[y][x] = number
            taken[number] += 1
    for number, dots in enumerate(taken):
        narrow = shares[number] / whole * 2 * math.pi * middle / 2  # the arc of the slice half-way to the rim
        if (dots and narrow >= 1) or not shares[number]:
            continue
        turn = (edges[number] + edges[number + 1]) / 2 / whole * 2 * math.pi
        for step in range(int(middle) + 1):
            grid[round(middle - step * math.cos(turn))][round(middle + step * math.sin(turn))] = number
    return grid


def pie(shares: Sequence[float], rows: int, styles: Sequence[str] = (), *, gaps: bool = False) -> list[str]:
    """The circle as lines of Braille; ``styles[i]`` is the colour of slice ``i``.

    With ``gaps`` a line of empty dots parts every slice from the one before it, except in the very centre.
    """
    grid = sector_grid(shares, rows)
    size = len(grid)
    middle = (size - 1) / 2
    edges = [0.0]
    for share in shares:
        edges.append(edges[-1] + share)
    canvas = Canvas(size // 2, size // 4)
    # A smaller slice sets the cells of its border last, so it is the one seen there and not its bigger neighbour
    for number in sorted(range(len(shares)), key=lambda item: shares[item], reverse=True):
        style = styles[number] if number < len(styles) else ""
        edge = edges[number] / (edges[-1] or 1.0) * 2 * math.pi
        for y in range(size):
            for x in range(size):
                if grid[y][x] != number:
                    continue
                across, down = x - middle, y - middle
                reach = math.hypot(across, down)
                if gaps and number and reach > 2:
                    away = abs((math.atan2(across, -down) % (2 * math.pi)) - edge)
                    if min(away, 2 * math.pi - away) * reach < 1:
                        continue
                canvas.set(x, y, style)
    return [line.rstrip("\u2800") for line in canvas.text()]


def _tint(kind: str, pal: Palette) -> str:
    """The colour of a class's slice: the same its icon has in the legend."""
    return pal.tint(seen(rgb(COLOURS.get(kind, "")) or rgb(ICON_COLOURS["share"])))


def _legend(pf: Portfolio, held: Sequence[Slice], pal: Palette, width: int) -> list[str]:
    """A line for every class: its icon, its name, what it is worth and its share; the worth gives way first."""
    marks = [icon(piece.kind, COLOURS.get(piece.kind, ""), pal) for piece in held]
    names = [KIND_NAMES.get(piece.kind, kind_title(piece.kind)) for piece in held]
    percents = [fmt_pct(piece.share, sign=False) for piece in held]
    amounts = [fmt_money(piece.worth, pf.currency) for piece in held] + [fmt_money(pf.total, pf.currency)]
    name_w = max(dwidth(name) for name in names)
    amount_w = max(dwidth(amount) for amount in amounts)
    worth_it = 2 + 2 + name_w + 2 + amount_w + 2 + 6 <= width  # whether the column of what every class is worth fits
    rows = []
    for number in range(len(held)):
        cells = [pad(names[number], name_w)] + ([pad(amounts[number], amount_w, ">")] if worth_it else [])
        rows.append("  " + marks[number] + " " + "  ".join([*cells, pad(percents[number], 6, ">")]))
    if pf.total is not None:
        whole = [pad("Итого", name_w)] + ([pad(amounts[-1], amount_w, ">")] if worth_it else [])
        rows.append(pal.wrap("  " + "  ".join([*whole, pad(fmt_pct(Decimal(100), sign=False), 6, ">")]), DIM))
    return rows


def render_structure(pf: Portfolio, pal: Palette, width: int, height: int) -> list[str]:
    """The circle with the legend: every class named beside it, and what is not known about the whole."""
    held = slices(pf)
    if not held:
        return ["  Позиций нет."]
    legend = _legend(pf, held, pal, width)
    remarks = notes(pf, pal)
    valued = all(piece.share is not None for piece in held)
    # Where the circle goes: next to the legend when it is tall enough there, above it otherwise, and nowhere
    # when in neither place it would be a circle rather than a blob.
    beside = min(MAX_ROWS, (width - max(dwidth(line) for line in legend) - 4) // 2, height - len(remarks))
    above = min(MAX_ROWS, (width - 2) // 2, height - len(legend) - len(remarks) - 1)
    rows, layout = (beside, "beside") if beside >= LEAST_ROWS else (above, "above") if above >= 6 else (0, "nowhere")
    drawn = (
        pie(
            [float(piece.share) / 100 for piece in held],
            rows,
            [_tint(piece.kind, pal) for piece in held],
            gaps=not pal.enabled or pal.colors < 256,
        )
        if rows and valued
        else []
    )
    out = []
    if drawn and layout == "beside":  # the legend to the right of the circle
        for number in range(max(len(drawn), len(legend))):
            head = " " + pad(drawn[number] if number < len(drawn) else "", 2 * rows + 2)
            out.append(head + (legend[number] if number < len(legend) else ""))
    elif drawn:  # above the legend, in the middle of the row
        indent = " " * max(0, (width - 2 * rows) // 2)
        out += [indent + line for line in drawn] + ["", *legend]
    else:
        out += legend
        if valued:
            out.append(pal.wrap(f"  Прим.: окно {width}×{height} — без круга", DIM))  # short: it must fit too
        else:
            out.append(pal.wrap("  Прим.: у части портфеля нет оценки — круг не нарисован", DIM))
    if remarks:
        out += ["", *remarks]
    return [cut(line, width) for line in out]


__all__ = ["COLOURS", "Slice", "pie", "render_structure", "sector_grid", "slices"]
