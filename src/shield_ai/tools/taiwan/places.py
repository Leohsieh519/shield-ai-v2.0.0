"""台灣地名的常見寫法（`cwa_forecast`、`cwa_observation`、`ncdr_alerts` 共用，#233 提案第 6 節）。

模型或使用者給的地名可能是英文（Taichung、Hsinchu County）、台 / 臺混用、簡體字，
或少了「市」「縣」「區」。在工具裡轉成 API 用的寫法，不要讓模型猜。
"""

import re

ALL_REGIONS = (
    "臺北市", "新北市", "桃園市", "臺中市", "臺南市", "高雄市",
    "基隆市", "新竹市", "新竹縣", "苗栗縣", "彰化縣", "南投縣",
    "雲林縣", "嘉義市", "嘉義縣", "屏東縣", "宜蘭縣", "花蓮縣",
    "臺東縣", "澎湖縣", "金門縣", "連江縣",
)  # fmt: skip
MAJOR_CITIES = ("臺北市", "新北市", "桃園市", "臺中市", "臺南市", "高雄市")

_VARIANTS = str.maketrans({
    "台": "臺", "园": "園", "县": "縣", "龙": "龍", "湾": "灣",
    "当": "當", "发": "發", "务": "務", "报": "報", "门": "門",
    "关": "關", "体": "體", "点": "點", "时": "時", "气": "氣",
    "温": "溫", "湿": "濕", "风": "風", "云": "雲",
    "东": "東", "义": "義", "兰": "蘭", "莲": "蓮", "连": "連",
    "区": "區", "乡": "鄉", "镇": "鎮", "桥": "橋", "庄": "莊",
    "营": "營", "头": "頭", "罗": "羅", "树": "樹", "芦": "蘆",
    "滨": "濱", "鸟": "鳥", "凤": "鳳", "冈": "岡", "万": "萬",
})  # fmt: skip

# 英文（含常見的舊拼法）→ 縣市名稱去掉「市」「縣」；有寫 City / County 時再補回去
_ENGLISH = {
    "taipei": "臺北", "new taipei": "新北", "taoyuan": "桃園", "taichung": "臺中",
    "tainan": "臺南", "kaohsiung": "高雄", "keelung": "基隆", "hsinchu": "新竹",
    "miaoli": "苗栗", "changhua": "彰化", "nantou": "南投", "yunlin": "雲林",
    "chiayi": "嘉義", "pingtung": "屏東", "yilan": "宜蘭", "ilan": "宜蘭",
    "hualien": "花蓮", "taitung": "臺東", "penghu": "澎湖", "kinmen": "金門",
    "lienchiang": "連江", "matsu": "連江",
}  # fmt: skip
_ENGLISH_SUFFIX = re.compile(r"^(.+?)\s+(city|county)$")
_TOWN_SUFFIXES = ("區", "鄉", "鎮", "市")


def normalize(text: str) -> str:
    """英文縣市轉成中文，台 → 臺，簡體轉繁體；其他寫法原樣（去掉前後空白）。"""
    name = text.strip()
    key = re.sub(r"[\s_-]+", " ", name.lower())
    suffix = ""
    if m := _ENGLISH_SUFFIX.match(key):
        key, suffix = m.group(1), "市" if m.group(2) == "city" else "縣"
    if key in _ENGLISH:
        return _ENGLISH[key] + suffix
    return name.translate(_VARIANTS)


def match_counties(text: str) -> list[str]:
    """完全相符優先，否則找包含這段文字的縣市（「嘉義」→ 嘉義市、嘉義縣）。"""
    name = normalize(text)
    if name in ALL_REGIONS:
        return [name]
    return [region for region in ALL_REGIONS if name and name in region]


def split_county(text: str) -> tuple[list[str], str]:
    """「臺北市中山區」「台北中山區」→ (["臺北市"], "中山區")；開頭不是縣市時是 ([], 原文)。

    省略「市」「縣」而且有兩個縣市同名時都回傳（「嘉義東區」→ 嘉義市、嘉義縣）。
    """
    name = normalize(text)
    for county in ALL_REGIONS:
        if name.startswith(county):
            return [county], name.removeprefix(county).strip()
    if name.startswith("新北投"):  # 在臺北市北投區，不是「新北」市
        return [], name
    counties = [county for county in ALL_REGIONS if county[:2] == name[:2]]
    return (counties, name[2:].strip()) if counties else ([], name)


def same_town(town: str, name: str) -> bool:
    """鄉鎮市區全名相符，或只少了最後的「區」「鄉」「鎮」「市」（「淡水」= 淡水區）。"""
    return town == name or (town[:-1] == name and town.endswith(_TOWN_SUFFIXES))
