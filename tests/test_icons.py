import pytest

from tinvest_cli import ansi
from tinvest_cli.ansi import ANY_COLOUR, Palette, color_depth
from tinvest_cli.icons import SHAPES, icon, rgb, seen
from tinvest_cli.models import KIND_ORDER, Instrument

from . import data

GOLD, LUKOIL = "#be9b5c", "#e31d24"  # as the live API names them


def test_a_metal_a_share_a_bond_and_money_each_have_their_shape():
    assert {kind: SHAPES[kind] for kind in ("metal", "share", "bond", "currency")} == {
        "metal": "▲",
        "share": "●",
        "bond": "■",
        "currency": "◆",
    }
    assert all(kind in SHAPES for kind in KIND_ORDER)  # every kind the CLI knows is drawn, and so is one it does not
    assert icon("something-new", "", Palette(False)) == "•"
    assert all(len(glyph) == 1 for glyph in SHAPES.values())  # one column wide, whatever the kind


def test_the_colour_comes_from_the_icon_and_24_bit_terminals_get_it_untouched():
    true, plain = Palette(True, colors=ANY_COLOUR), Palette(False)
    assert icon("share", LUKOIL, true) == "\x1b[38;2;227;29;36m●\x1b[0m"  # Lukoil is red
    assert icon("metal", GOLD, true) == "\x1b[38;2;190;155;92m▲\x1b[0m"  # and gold is golden
    assert icon("share", LUKOIL, plain) == "●"  # without colour the shape is all that is left


def test_what_has_no_icon_of_its_own_takes_the_colour_of_its_kind():
    true = Palette(True, colors=ANY_COLOUR)
    assert icon("bond", "", true) == "\x1b[38;2;143;122;214m■\x1b[0m"  # bonds have no icon in the API
    assert icon("currency", "", true) == icon("currency", "not a colour", true) == "\x1b[38;2;197;203;211m◆\x1b[0m"


@pytest.mark.parametrize(
    "colour, drawn",
    (
        ("#000000", (140, 140, 140)),  # Apple's and platinum's icon is black: no shape at all on a dark terminal
        ("#F6F8FA", (196, 209, 222)),  # the dollar's is white: taken down a little, to stay apart from a white one
        ("#309c0b", (56, 181, 13)),  # Sberbank's green, too dark: lightened
        (GOLD, (190, 155, 92)),  # gold and silver need nothing
        ("#b8b8bb", (184, 184, 187)),
    ),
)
def test_a_colour_is_drawn_so_that_it_can_be_seen(colour, drawn):
    assert seen(rgb(colour)) == drawn


def test_rgb_reads_what_the_api_writes():
    assert rgb("#e31d24") == (227, 29, 36) and rgb(" E31D24 ") == (227, 29, 36) and rgb("#f00") == (255, 0, 0)
    assert rgb("") is None and rgb("#12345") is None and rgb("red") is None


def test_terminals_with_fewer_colours_get_the_nearest_one():
    # the 6 × 6 × 6 cube of xterm: red 160, green 70, blue 31, and 137 is gold to the eye
    deep = Palette(True, colors=256)
    assert icon("share", LUKOIL, deep) == "\x1b[38;5;160m●\x1b[0m"
    assert icon("metal", GOLD, deep) == "\x1b[38;5;137m▲\x1b[0m"
    assert icon("share", "#117cbf", deep) == "\x1b[38;5;31m●\x1b[0m"
    # the first terminals' sixteen: red, and never black, whatever the icon's colour
    basic = Palette(True)
    assert icon("share", LUKOIL, basic) == "\x1b[31m●\x1b[0m"
    assert icon("share", "#000000", basic) == "\x1b[90m●\x1b[0m"
    assert icon("metal", GOLD, basic) == "\x1b[90m▲\x1b[0m"


def test_apples_own_terminal_gets_any_shade_only_since_macos_26(monkeypatch):
    for name in ("COLORTERM", "TERM", "TERM_PROGRAM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM_PROGRAM", "Apple_Terminal")
    monkeypatch.setattr(ansi.platform, "mac_ver", lambda: ("27.2.1", ("", "", ""), ""))
    assert color_depth() == ANY_COLOUR  # macOS 26 taught it: the shade of the icon is drawn as it is
    monkeypatch.setattr(ansi.platform, "mac_ver", lambda: ("15.6", ("", "", ""), ""))
    assert color_depth() == 256  # before: a colour of any shade is drawn as no colour at all
    monkeypatch.setenv("TERM", "xterm")  # and it is known to have 256, whatever its TERM says
    assert color_depth() == 256


@pytest.mark.parametrize(
    "environment, depth",
    (
        ({"COLORTERM": "truecolor"}, ANY_COLOUR),
        ({"COLORTERM": "24bit", "TERM": "xterm-256color"}, ANY_COLOUR),
        ({"TERM": "xterm-direct"}, ANY_COLOUR),
        ({"TERM": "xterm-256color"}, 256),
        ({"TERM": "tmux-256color"}, 256),
        ({"COLORTERM": "yes"}, 256),
        ({"TERM": "xterm"}, 16),
        ({"TERM": "screen"}, 16),
        ({}, 16),
    ),
)
def test_how_many_colours_the_terminal_is_given_credit_for(monkeypatch, environment, depth):
    for name in ("COLORTERM", "TERM", "TERM_PROGRAM"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    assert color_depth() == depth


def test_the_colour_of_the_icon_is_read_from_the_card_and_cached_with_it(tmp_path):
    card = data.instrument("BBG004731032", data._uid(77), "LKOH", "TQBR", "ЛУКОЙЛ", "share", "RUB")
    assert Instrument.from_api(card).color == ""  # a card without a brand has no colour
    card["brand"] = {"logoName": "RU0009024277.png", "logoBaseColor": LUKOIL, "textColor": "#ffffff"}
    assert Instrument.from_api(card).color == LUKOIL
    del card["brand"]["logoBaseColor"]
    card["brand"]["logo_base_color"] = " " + GOLD  # the snake-case spelling, as the bond card is served
    assert Instrument.from_api(card).color == GOLD
