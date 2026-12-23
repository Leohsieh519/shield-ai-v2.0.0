"""台灣地名的常見寫法（#233 提案第 6 節）。"""

import pytest

from shield_ai.tools.taiwan.places import match_counties, normalize, same_town, split_county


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


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("台北市中山區", (["臺北市"], "中山區")),
        ("台北中山區", (["臺北市"], "中山區")),
        ("新北板桥", (["新北市"], "板橋")),
        ("嘉義東區", (["嘉義市", "嘉義縣"], "東區")),
        ("花蓮市", (["花蓮縣"], "市")),
        ("中山區", ([], "中山區")),
        ("新北投", ([], "新北投")),  # 臺北市北投區的地名
        ("", ([], "")),
    ],
)
def test_split_county(text: str, expected: tuple[list[str], str]) -> None:
    assert split_county(text) == expected


@pytest.mark.parametrize(
    ("text", "county"),
    [
        ("台东", "臺東縣"),
        ("屏东县", "屏東縣"),
        ("宜兰", "宜蘭縣"),
        ("花莲", "花蓮縣"),
        ("连江", "連江縣"),
        ("嘉义县", "嘉義縣"),
        ("云林", "雲林縣"),
        ("桃园", "桃園市"),
        ("新竹县", "新竹縣"),
        ("金门", "金門縣"),
    ],
)
def test_simplified_county_names(text: str, county: str) -> None:
    assert match_counties(text) == [county]


@pytest.mark.parametrize(
    ("text", "town"), [("信义区", "信義區"), ("板桥", "板橋區"), ("凤山区", "鳳山區")]
)
def test_simplified_town_names(text: str, town: str) -> None:
    assert same_town(town, normalize(text))


def test_same_town() -> None:
    assert same_town("淡水區", "淡水區")
    assert same_town("淡水區", "淡水")
    assert same_town("秀林鄉", "秀林")
    assert same_town("竹北市", "竹北")
    assert not same_town("淡水區", "淡")
    assert not same_town("中山區", "中")
