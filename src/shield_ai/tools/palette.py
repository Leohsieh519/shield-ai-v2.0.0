"""Office 檔的配色：內建幾套，或由使用者指定的顏色算出整套（#711）。

寫在第一個標題後面：`# 標題 {forest}`，或 `# 標題 {#0B2545 #1D9A9A}`（主色、強調色）。
"""

import colorsys
import re
from typing import NamedTuple

TEXT_CONTRAST = 4.5
SHAPE_CONTRAST = 3
"""WCAG AA：一般文字 4.5，大字與圖形 3。"""

_TAG = re.compile(r"\s*\{([^{}]*)\}$")
_COLOURS = re.compile(r"#([0-9a-fA-F]{6})(?:[\s,、]+#([0-9a-fA-F]{6}))?")


class Palette(NamedTuple):
    text: str
    background: str
    dark: str
    """封面與章節頁的底色。"""
    soft: str
    main: str
    accent: str
    """色條與裝飾；使用者指定時可能很淺，不能拿來寫字。"""
    mute: str

    @property
    def on_accent(self) -> str:
        """寫在強調色上面的文字。"""
        readable = contrast(self.accent, self.background) >= SHAPE_CONTRAST
        return self.background if readable else self.text


PALETTES = {
    "ocean": Palette("24323D", "FFFFFF", "0B2545", "EAF2F5", "13315C", "14807F", "5F707D"),
    "forest": Palette("26332D", "FFFFFF", "17352B", "EBF2EC", "1F4D3D", "A8761A", "5F7067"),
    "warm": Palette("3B2A25", "FFFBF5", "4A1D1F", "F8EBDD", "7A2E2E", "C2601A", "7D665D"),
    "grape": Palette("2E2838", "FFFFFF", "2A1A4A", "F1EDF8", "4B2E83", "C2407A", "6E6680"),
}


class Choice(NamedTuple):
    title: str
    """去掉配色後的標題。"""
    palette: Palette
    advice: tuple[str, ...] = ()


def choose(title: str) -> Choice:
    """標題最後寫的配色；沒寫就用 `ocean`，看不懂就丟出 `ValueError`，訊息給模型看。"""
    found = _TAG.search(title)
    if not found:
        return Choice(title, PALETTES["ocean"])
    rest, wanted = title[: found.start()], found[1].strip()
    if wanted in PALETTES:
        return Choice(rest, PALETTES[wanted])
    if colours := _COLOURS.fullmatch(wanted):
        palette, advice = _custom(colours[1].upper(), (colours[2] or "").upper())
        return Choice(rest, palette, advice)
    raise ValueError(
        f"沒有「{wanted}」這套配色，可以用 {'、'.join(PALETTES)}，或主色與強調色，"
        "例如 {#0B2545 #1D9A9A}"
    )


def _custom(main: str, accent: str) -> tuple[Palette, tuple[str, ...]]:
    """由主色算出整套。主色會用來寫標題，太淺時不能照用。"""
    asked, advice = main, ""
    if contrast(main, "FFFFFF") < SHAPE_CONTRAST:
        # 黃、粉紅這類很淺的顏色硬調深會變混濁：改當色條，標題用深色
        if not accent or contrast(accent, "FFFFFF") < TEXT_CONTRAST:
            hue, _, vivid = _parts(main)
            accent = accent or _colour(hue, 0.24, min(vivid, 0.45))
            accent = _darken(accent, TEXT_CONTRAST)
        main, accent = accent, main
        advice = f"#{asked} 太淺，寫標題會看不清楚，改當色條的顏色；標題用 #{main}"
    elif contrast(main, "FFFFFF") < TEXT_CONTRAST:
        main = _darken(main, TEXT_CONTRAST)
        advice = f"#{asked} 寫標題有點淺，調深成 #{main}"
    hue, light, vivid = _parts(main)
    palette = Palette(
        text=_colour(hue, 0.19, min(vivid, 0.2)),
        background="FFFFFF",
        dark=_colour(hue, min(light, 0.17), min(vivid, 0.75)),
        soft=_colour(hue, 0.95, min(vivid, 0.45)),
        main=main,
        accent=accent or _partner(hue, vivid),
        mute=_darken(_colour(hue, 0.45, min(vivid, 0.12)), TEXT_CONTRAST),
    )
    return palette, (advice,) if advice else ()


def _partner(hue: float, vivid: float) -> str:
    """沒有指定強調色時：冷色配金色，暖色與灰、黑配青綠。不用正對面的顏色，才不會紅配綠。"""
    cool = vivid >= 0.1 and 0.17 < hue < 0.85
    return PALETTES["forest" if cool else "ocean"].accent


def _darken(colour: str, wanted: float) -> str:
    """同一個色相往深的調，直到在白底上的對比足夠。"""
    hue, light, vivid = _parts(colour)
    while contrast(colour, "FFFFFF") < wanted:
        light -= 0.01
        colour = _colour(hue, light, vivid)
    return colour


def _parts(colour: str) -> tuple[float, float, float]:
    """色相、亮度、鮮豔度。"""
    return colorsys.rgb_to_hls(*(int(colour[at : at + 2], 16) / 255 for at in (0, 2, 4)))


def _colour(hue: float, light: float, vivid: float) -> str:
    return "".join(
        f"{round(part * 255):02X}" for part in colorsys.hls_to_rgb(hue, max(light, 0), vivid)
    )


def contrast(first: str, second: str) -> float:
    """兩個顏色的對比，1 到 21。"""
    high, low = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _luminance(colour: str) -> float:
    red, green, blue = (
        part / 12.92 if part <= 0.03928 else ((part + 0.055) / 1.055) ** 2.4
        for part in (int(colour[at : at + 2], 16) / 255 for at in (0, 2, 4))
    )
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue
