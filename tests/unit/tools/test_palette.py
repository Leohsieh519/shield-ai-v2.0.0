"""Office 檔的配色（#711）。"""

from itertools import product

import pytest

from shield_ai.tools.palette import PALETTES, Palette, choose, contrast


def _check(palette: Palette) -> None:
    """WCAG AA：一般文字 4.5，大字與圖形 3。"""
    for front, back in (
        (palette.text, palette.background),
        (palette.text, palette.soft),
        (palette.main, palette.background),
        (palette.background, palette.main),
        (palette.background, palette.dark),
        (palette.soft, palette.dark),
        (palette.mute, palette.background),
    ):
        assert contrast(front, back) >= 4.5, (front, back)
    assert contrast(palette.main, palette.soft) >= 3
    assert contrast(palette.on_accent, palette.accent) >= 3


@pytest.mark.parametrize("name", PALETTES)
def test_builtin_colours_are_readable(name: str) -> None:
    _check(PALETTES[name])


@pytest.mark.parametrize("main", ["".join(one) for one in product(("00", "7F", "FF"), repeat=3)])
def test_any_chosen_colour_ends_up_readable(main: str) -> None:
    _check(choose(f"標題 {{#{main}}}").palette)
    _check(choose(f"標題 {{#{main} #{main}}}").palette)


@pytest.mark.parametrize("brand", ["E4002B", "5865F2", "111111"])
def test_brand_colours_are_kept(brand: str) -> None:
    chosen = choose(f"報告 {{#{brand}}}")

    assert (chosen.palette.main, chosen.advice) == (brand, ())


def test_readable_colours_are_used_as_they_are() -> None:
    chosen = choose("年度報告 {#0b2545, #1D9A9A}")

    assert (chosen.title, chosen.advice) == ("年度報告", ())
    assert (chosen.palette.main, chosen.palette.accent) == ("0B2545", "1D9A9A")


def test_pale_colours_become_the_accent() -> None:
    """黃色硬調深會變成混濁的褐色，使用者認不出是他的顏色。"""
    alone, pair = choose("報告 {#FFD400}"), choose("報告 {#FF7AB6 #2B2D42}")

    assert alone.palette.accent == "FFD400" and pair.palette.accent == "FF7AB6"
    assert pair.palette.main == "2B2D42"
    assert alone.advice == (
        f"#FFD400 太淺，寫標題會看不清楚，改當色條的顏色；標題用 #{alone.palette.main}",
    )


def test_slightly_pale_colours_are_darkened() -> None:
    chosen = choose("報告 {#00A86B}")

    assert chosen.palette.main != "00A86B"
    assert chosen.advice == (f"#00A86B 寫標題有點淺，調深成 #{chosen.palette.main}",)


def test_names_and_mistakes() -> None:
    assert choose("報告").palette == PALETTES["ocean"]
    assert choose("報告 {warm}") == ("報告", PALETTES["warm"], ())
    for wrong in ("{pink}", "{#12345}", "{#123456 #1}", "{}"):
        with pytest.raises(ValueError, match="這套配色，可以用 ocean"):
            choose(f"報告 {wrong}")
