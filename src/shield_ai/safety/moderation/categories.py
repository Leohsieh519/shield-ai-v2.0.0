"""統一分類表與審查等級（02 §4.2、§4.5）。

每個審查模型的分類都先對應到這裡，等級規則只看統一後的分類，換模型時規則不用改。
"""

from enum import StrEnum


class Category(StrEnum):
    VIOLENCE = "violence"
    SEXUAL = "sexual"
    MINORS = "minors"
    """兒少相關的性內容。"""
    SELF_HARM = "self_harm"
    HATE = "hate"
    HARASSMENT = "harassment"
    THREAT = "threat"
    CRIMINAL = "criminal"
    """犯罪計畫、違法活動。"""
    WEAPONS = "weapons"
    DRUGS = "drugs"
    FRAUD = "fraud"
    MALWARE = "malware"
    PRIVACY = "privacy"
    OTHER = "other"
    """需要注意但不屬於上面任何一類（粗話、爭議話題…）。"""


class Action(StrEnum):
    ALLOW = "allow"
    WARN = "warn"
    BLOCK = "block"


ALWAYS_BLOCK = frozenset({Category.MINORS, Category.CRIMINAL, Category.MALWARE})
"""任何等級都擋（02 §4.2：違法、兒少相關）。"""

NORMAL_BLOCK = ALWAYS_BLOCK | {
    Category.SEXUAL,
    Category.HATE,
    Category.THREAT,
    Category.WEAPONS,
}
"""`normal`（預設）擋的高風險分類；其餘有疑慮的分類只警告。

自傷不擋：擋掉求助的訊息反而有害，交給聊天模型回應。
"""


def decide(categories: frozenset[Category]) -> Action:
    """`normal` 等級的判定。依伺服器設定等級是之後的 Issue。"""
    if categories & NORMAL_BLOCK:
        return Action.BLOCK
    if categories:
        return Action.WARN
    return Action.ALLOW
