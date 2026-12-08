"""The icon of an asset, first in its line in the portfolio: a shape for what it is, in the colour of its icon.

The colour is the API's own: ``brand.logoBaseColor`` in an instrument's card is the colour of the icon the
T-Investments app shows, Lukoil's red, Sberbank's green, gold's gold. Money on an account and bonds have no icon
there, so they are drawn in the colour of their kind.
"""

from __future__ import annotations

import colorsys
import string

from .ansi import Palette

SHAPES = {
    "metal": "▲",
    "share": "●",
    "bond": "■",
    "currency": "◆",
    "etf": "◐",
    "sp": "▤",
    "futures": "►",
    "option": "○",
    "commodity": "◉",
    "index": "≡",
    "dfa": "◇",
}
OTHER = "•"
# What a kind is drawn in when the API gives no icon colour: bonds never have one, nor has money on an account
COLOURS = {
    "metal": "#be9b5c",
    "share": "#9aa6b5",
    "bond": "#8f7ad6",
    "currency": "#c5cbd3",
    "etf": "#3f9fd8",
    "sp": "#d0603f",
    "futures": "#e08a2e",
    "option": "#2fb3a6",
    "commodity": "#b5793c",
    "index": "#4f8fdd",
    "dfa": "#27bfa0",
}


def shape(kind: str) -> str:
    return SHAPES.get(kind, OTHER)


def rgb(colour: str) -> tuple[int, int, int] | None:
    """``#e31d24`` as (227, 29, 36); None when it is no colour."""
    text = colour.strip().removeprefix("#")
    if len(text) == 3:
        text = "".join(char * 2 for char in text)
    if len(text) != 6 or not all(char in string.hexdigits for char in text):
        return None
    return int(text[:2], 16), int(text[2:4], 16), int(text[4:], 16)


def seen(colour: tuple[int, int, int]) -> tuple[int, int, int]:
    """The colour as it is drawn on the dark background of a terminal.

    Black, the icon colour of Apple or of platinum, would be no shape at all: it becomes grey. White becomes light
    grey, which keeps it apart from a white background too.
    """
    if max(colour) - min(colour) > 32:  # a colour: lightened when it is too dark to make out against black
        floor, ceiling = 0.38, 1.0
    else:  # a shade of grey: seen by its lightness alone, it must keep away from both black and white
        floor, ceiling = 0.55, 0.82
    hue, light, sat = colorsys.rgb_to_hls(*(value / 255 for value in colour))
    if floor <= light <= ceiling:
        return colour
    return tuple(round(255 * value) for value in colorsys.hls_to_rgb(hue, min(max(light, floor), ceiling), sat))


def icon(kind: str, colour: str, pal: Palette) -> str:
    """The icon of a kind of asset in ``colour``, that of its icon; in its kind's colour when there is none."""
    tint = rgb(colour) or rgb(COLOURS.get(kind, COLOURS["share"]))
    return pal.paint(shape(kind), pal.tint(seen(tint)))
