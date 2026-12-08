from __future__ import annotations

import os
import platform
from typing import TextIO

RESET = "\x1b[0m"

BOLD, DIM, REVERSE = 1, 2, 7
BLACK, RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = range(30, 38)
BRIGHT = 60  # added to a colour: 30 black → 90 bright black; a colour's background is 10 more than its foreground
# The sixteen colours of every colour terminal, as xterm draws them: a colour of another shade comes nearest to one
_BASIC = (
    (0, 0, 0),
    (205, 0, 0),
    (0, 205, 0),
    (205, 205, 0),
    (0, 0, 238),
    (205, 0, 205),
    (0, 205, 205),
    (229, 229, 229),
    (127, 127, 127),
    (255, 0, 0),
    (0, 255, 0),
    (255, 255, 0),
    (92, 92, 255),
    (255, 0, 255),
    (0, 255, 255),
    (255, 255, 255),
)
# The 240 colours of xterm beyond the first sixteen, which are the terminal theme's own: a 6 × 6 × 6 cube, then
# twenty-four shades of grey
_LEVELS = (0, 95, 135, 175, 215, 255)
_XTERM = tuple(
    [(_LEVELS[red], _LEVELS[green], _LEVELS[blue]) for red in range(6) for green in range(6) for blue in range(6)]
    + [(8 + 10 * step,) * 3 for step in range(24)]
)
ANY_COLOUR = 16_777_216  # 24-bit colour
# Terminals that draw a colour of any shade without saying so in COLORTERM
_TRUECOLOR = ("iTerm.app", "WezTerm", "WarpTerminal", "ghostty", "vscode", "Hyper")


def _macos_at_least(wanted: int) -> bool:
    try:
        return int(platform.mac_ver()[0].split(".")[0]) >= wanted
    except (IndexError, ValueError):  # not a macOS, or a version that does not read as one
        return False


def color_depth() -> int:
    """How many colours the terminal draws: any shade, 256, or the sixteen of the first colour terminals.

    A terminal that draws any shade says so in COLORTERM, or is one known to. Apple's own learned it with macOS 26:
    before that it draws a colour of any shade as no colour at all, so it gets 256. A terminal left unnamed gets 256
    when its TERM says so, and the sixteen otherwise.
    """
    term = os.environ.get("TERM", "")
    colorterm = os.environ.get("COLORTERM", "").lower()
    program = os.environ.get("TERM_PROGRAM")
    if colorterm in ("truecolor", "24bit") or "direct" in term or program in _TRUECOLOR:
        return ANY_COLOUR
    if program == "Apple_Terminal":
        return ANY_COLOUR if _macos_at_least(26) else 256
    return 256 if "256color" in term or colorterm else 16


def _distance(first: tuple[int, int, int], second: tuple[int, int, int]) -> float:
    """How far apart two colours are to the eye: green matters most, blue least."""
    mean = (first[0] + second[0]) / 2
    weights = (2 + mean / 256, 4, 2 + (255 - mean) / 256)
    return sum(weight * (one - other) ** 2 for weight, one, other in zip(weights, first, second, strict=True))


class Palette:
    """ANSI styles; every property is an empty string when colors are off."""

    def __init__(self, enabled: bool, colors: int = 16) -> None:
        self.enabled = enabled
        self.colors = colors  # what the terminal draws: any shade, 256 or 16; a colour comes nearest to one of them

    def code(self, *codes: int) -> str:
        if not all(isinstance(code, int) for code in codes):
            raise TypeError("SGR codes expected; a style string goes through Palette.paint()")
        return "\x1b[" + ";".join(map(str, codes)) + "m" if self.enabled else ""

    def wrap(self, text: str, *codes: int) -> str:
        code = self.code(*codes)
        return f"{code}{text}{RESET}" if code and text else text

    @property
    def bold(self) -> str:
        return self.code(BOLD)

    @property
    def dim(self) -> str:
        return self.code(DIM)

    @property
    def inverse(self) -> str:
        return self.code(REVERSE)

    @property
    def red(self) -> str:
        return self.code(RED, BOLD)

    @property
    def green(self) -> str:
        return self.code(GREEN, BOLD)

    @property
    def yellow(self) -> str:
        return self.code(YELLOW)

    @property
    def magenta(self) -> str:
        return self.code(MAGENTA)

    @property
    def cyan(self) -> str:
        return self.code(CYAN)

    @property
    def line(self) -> str:
        return self.code(WHITE, BOLD)

    @property
    def average(self) -> str:
        """The price that was paid for what is held: green, like the profit it measures."""
        return self.green

    def of_change(self, value) -> str:
        """Style for a signed number: green for profit, red for loss, default for zero."""
        if value is None or not value:
            return ""
        return self.green if value > 0 else self.red

    def tint(self, rgb: tuple[int, int, int]) -> str:
        """Style of a colour given as (red, green, blue): the icon of a share is never one of the sixteen."""
        if not self.enabled:
            return ""
        if self.colors >= ANY_COLOUR:
            return self.code(38, 2, *rgb)
        if self.colors >= 256:
            nearest = min(range(len(_XTERM)), key=lambda index: _distance(rgb, _XTERM[index]))
            return self.code(38, 5, 16 + nearest)
        nearest = min(range(1, 16), key=lambda index: _distance(rgb, _BASIC[index]))  # never black: it would vanish
        return self.code(30 + nearest % 8 + BRIGHT * (nearest // 8))

    def paint(self, text: str, style: str) -> str:
        """Apply a style produced by one of the properties above."""
        return f"{style}{text}{RESET}" if style and text and self.enabled else text


def colors_enabled(stream: TextIO, mode: str = "auto") -> bool:
    if mode == "always":
        return True
    if mode == "never":
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return stream.isatty() and os.environ.get("TERM") != "dumb"
