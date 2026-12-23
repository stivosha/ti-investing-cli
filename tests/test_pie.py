"""The pie chart of the structure tab: the slices, the circle, the legend, and that it fits every terminal."""

import math
import re
from collections import Counter
from dataclasses import replace
from decimal import Decimal

import pytest

from tinvest_cli import custom
from tinvest_cli.ansi import ANY_COLOUR, Palette
from tinvest_cli.format import dwidth, fmt_pct, plain
from tinvest_cli.icons import SHAPES
from tinvest_cli.models import KIND_NAMES
from tinvest_cli.pie import pie, render_structure, sector_grid, slices
from tinvest_cli.service import combine

BRAILLE = re.compile(r"^[\u2800-\u28ff]*$")
EMPTY = "\u2800"  # a Braille cell with no dot in it
# a terminal's width and height, and where the circle goes there: beside the legend, above it, or nowhere
SIZES = (
    ((32, 6), "nowhere"),
    ((40, 6), "nowhere"),
    ((56, 10), "nowhere"),
    ((56, 30), "above"),
    ((64, 20), "beside"),
    ((80, 16), "beside"),
    ((120, 32), "beside"),
    ((200, 40), "beside"),
)


@pytest.fixture
def alone(tmp_path, monkeypatch) -> None:
    """The tests must not see the portfolios of the user's own that are on this machine."""
    monkeypatch.setenv("TINVEST_CONFIG_DIR", str(tmp_path / "config"))


def add_gold() -> None:
    custom.save(
        custom.parse(
            "gold",
            {
                "cash": {"RUB": "421.91"},
                "positions": [{"symbol": "GLDRUB_TOM", "qty": "1", "price": "9736"}],
            },
        )
    )


def dots(lines: list[str]) -> int:
    """How many dots are set in lines of Braille."""
    return sum(bin(ord(char) - 0x2800).count("1") for line in lines for char in plain(line) if char != EMPTY)


# ---- slices and circle ---------------------------------------------------------------------------


def test_the_slices_are_the_classes_the_portfolio_holds_the_biggest_first(service, alone):
    add_gold()
    pf = service.everything()
    held = slices(pf)
    worth = [piece.worth for piece in held]
    assert worth == sorted(worth, reverse=True) and all(value > 0 for value in worth)
    assert {piece.kind for piece in held} >= {"share", "bond", "currency", "metal"}
    for piece in held:
        assert float(piece.share) == pytest.approx(float(piece.worth / pf.total * 100))
    assert sum(piece.share for piece in held).quantize(Decimal("0.0001")) == 100  # the whole is cut up entirely

    cash = service.portfolio(service.select_account("4011111111"))
    unknown = slices(replace(cash, total=None))
    assert [piece.kind for piece in unknown] == [piece.kind for piece in slices(cash)]
    assert all(piece.share is None for piece in unknown)  # a part without a price: not guessed


def test_the_circle_is_round_and_every_slice_takes_its_share():
    grid = sector_grid([0.5, 0.3, 0.2], 12)
    assert len(grid) == len(grid[0]) == 48  # four dot rows to a screen row, and as many dot columns: a square
    assert grid[0][0] == grid[0][-1] == grid[-1][0] == grid[-1][-1] == -1  # the corners are outside
    assert grid[0][24] == 0 and grid[24][0] == 1 and grid[47][24] == 0  # the rim touches the middle of every side
    inside = Counter(value for row in grid for value in row if value >= 0)
    assert sum(inside.values()) == pytest.approx(math.pi * 23.5**2, rel=0.02)  # as many dots as the disc has room
    for number, share in enumerate((0.5, 0.3, 0.2)):
        assert inside[number] / sum(inside.values()) == pytest.approx(share, abs=0.01)
    assert grid[10][30] == 0 and grid[10][10] == 2  # clockwise from twelve: the first slice is on the right
    assert grid[40][10] == 1 and grid[40][40] == 0  # the second on the left under it, the first goes on below
    assert set(value for row in sector_grid([1.0], 8) for value in row) == {0, -1}  # one slice: the whole disc


def test_a_slice_narrower_than_a_dot_is_drawn_as_a_line():
    grid = sector_grid([0.99, 0.01], 12)
    thin = [(y, x) for y, row in enumerate(grid) for x, value in enumerate(row) if value == 1]
    assert len(thin) >= 12 and max(y for y, _ in thin) - min(y for y, _ in thin) >= 20  # from the centre to the rim
    assert all(x <= 24 and y <= 24 for y, x in thin)  # where its share of the turn is: just short of twelve
    lines = pie([0.99, 0.01], 8, ["", "\x1b[34m"])
    assert "\x1b[34m" in "".join(lines)  # in its own colour, over its bigger neighbour
    assert 4 <= sum("\x1b[34m" in line for line in lines) <= 8  # a line through the rows, not a wedge


def test_the_circle_comes_as_lines_of_braille():
    lines = pie([1.0], 8)
    assert len(lines) == 8 and all(BRAILLE.match(line) for line in lines)
    assert dwidth(lines[3]) == dwidth(lines[4]) == 16  # the middle rows run from edge to edge
    assert dwidth(lines[0]) == dwidth(lines[7]) and dwidth(lines[0]) < 16  # the top and the bottom are narrow
    assert all(line == line.rstrip(EMPTY) for line in lines)  # nothing empty is carried at the end of a row
    assert dots(pie([1.0], 8)) > dots(pie([1.0], 6))  # and the bigger it is, the more dots it has


def test_without_colour_the_slices_are_parted_by_gaps():
    whole, split = pie([1.0], 12), pie([0.5, 0.5], 12, gaps=True)
    assert dots(pie([0.5, 0.5], 12)) == dots(whole)  # with colour nothing is left out: the colours part the slices
    assert 0.9 < dots(split) / dots(whole) < 1  # without it a line of dots is left out where the two halves meet


# ---- the legend and the layout -------------------------------------------------------------------


def test_with_colour_every_slice_is_in_the_colour_of_its_class(service, alone):
    pal = Palette(True, colors=ANY_COLOUR)
    add_gold()
    pf = service.everything()
    lines = render_structure(pf, pal, 120, 32)
    circle = [line for line in lines if "⣿" in line]
    assert circle
    shapes = "".join(SHAPES.values())
    for piece in slices(pf):
        legend = next(line for line in lines if KIND_NAMES[piece.kind] in plain(line))
        tint = re.search(rf"(\x1b\[[0-9;]+m)[{shapes}]", legend)[1]  # the colour of the class's icon
        assert any(tint in line for line in circle), piece.kind  # is the colour of its slice
        assert fmt_pct(piece.share, sign=False) in plain(legend)
    assert any("Итого" in line and "100,00%" in line for line in map(plain, lines))


def test_with_sixteen_colours_the_slices_are_parted_by_gaps_too(service, alone):
    add_gold()
    pf = service.everything()
    few, many = (render_structure(pf, Palette(True, colors=number), 80, 16) for number in (16, 256))
    codes = [{style for line in lines for style in re.findall(r"\x1b\[[0-9;]+m", line)} for lines in (few, many)]
    assert len(codes[0]) < len(codes[1])  # two classes come as one colour there
    assert dots(few) < dots(many)  # so the gaps tell the slices apart, as without colour at all


def test_nothing_held_and_nothing_valued(service, alone):
    assert render_structure(combine([], "RUB"), Palette(False), 80, 20) == ["  Позиций нет."]
    lines = render_structure(replace(service.everything(), total=None), Palette(True, colors=ANY_COLOUR), 120, 30)
    shown = [plain(line) for line in lines]
    assert "круг не нарисован" in "".join(shown) and not any("⣿" in line for line in shown)
    assert any(line.rstrip().endswith("—") for line in shown)  # the share is not known: said, not guessed


@pytest.mark.parametrize(("size", "layout"), SIZES)
def test_it_fits_every_terminal_and_the_circle_gives_way_before_the_numbers(service, alone, size, layout):
    width, height = size
    add_gold()
    pf = service.everything()
    for pal in (Palette(False), Palette(True, colors=16), Palette(True, colors=ANY_COLOUR)):
        lines = render_structure(pf, pal, width, height)
        assert all(dwidth(line) <= width for line in lines), size
        shown = [plain(line) for line in lines]
        for piece in slices(pf):  # every class is named with its share, whatever the width
            row = next(line for line in shown if KIND_NAMES[piece.kind] in line)
            assert fmt_pct(piece.share, sign=False) in row, (piece.kind, size)
            assert ("₽" in row) is (width >= 56), size  # what a class is worth is the first to go
        whole = "".join(shown)
        assert ("⣿" in whole) is (layout != "nowhere"), size  # then the circle: the numbers are the point
        assert ("без круга" in whole) is (layout == "nowhere"), size
        if layout == "beside":  # the legend to the right of the circle: the two share the first row
            assert re.search(r"[\u2801-\u28ff]", shown[0]) and KIND_NAMES[slices(pf)[0].kind] in shown[0]
        elif layout == "above":  # too narrow for that: the circle goes first, the legend under it
            assert whole.index("⣿") < whole.index("Акции") and "⣿" not in shown[-1]
