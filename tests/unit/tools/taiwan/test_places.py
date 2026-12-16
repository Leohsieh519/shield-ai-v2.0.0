"""台灣地名的常見寫法（#233 提案第 6 節）。"""

import pytest

from shield_ai.tools.taiwan.places import match_counties, normalize, same_town


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (" 台北市 ", "臺北市"),
        ("Taipei", "臺北"),
        ("Taipei City", "臺北市"),
        ("new-taipei", "新北"),
        ("KAOHSIUNG CITY", "高雄市"),
        ("Hsinchu County", "新竹縣"),
        ("Ilan", "宜蘭"),
        ("Matsu", "連江"),
        ("花蓮县", "花蓮縣"),
        ("淡水區", "淡水區"),
        ("Tokyo", "Tokyo"),  # 不認得的英文原樣交給比對，找不到時工具會列出可用值
    ],
)
def test_normalize(text: str, expected: str) -> None:
    assert normalize(text) == expected


def test_match_counties() -> None:
    assert match_counties("臺中市") == ["臺中市"]
    assert match_counties("Chiayi") == ["嘉義市", "嘉義縣"]
    assert match_counties("Chiayi County") == ["嘉義縣"]
    assert match_counties("Tokyo") == []
    assert match_counties("  ") == []


def test_same_town() -> None:
    assert same_town("淡水區", "淡水區")
    assert same_town("淡水區", "淡水")
    assert same_town("秀林鄉", "秀林")
    assert same_town("竹北市", "竹北")
    assert not same_town("淡水區", "淡")
    assert not same_town("中山區", "中")
