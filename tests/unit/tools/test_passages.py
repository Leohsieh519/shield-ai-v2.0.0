"""從很長的內容裡挑出和問題有關的段落（#626）。"""

import time

import pytest

from shield_ai.tools.passages import MAX_FIND_CHARS, PAGE_CHARS, find_passages, read_part, scores

FILLER = "今天天氣很好，大家一起出門散步。\n\n" * 200
ENGLISH = "The weather was fine and people walked in the park.\n\n" * 200


@pytest.mark.parametrize(
    ("filler", "answer", "query"),
    [
        (FILLER, "女王養了三十多隻柯基犬。", "女王有幾隻柯基犬？"),
        (FILLER, "臺北車站在 1989 年改建。", "台北車站 改建"),
        (ENGLISH, "She married Philip in November 1947.", "When was the marriage?"),
        (ENGLISH, "Use asyncio.wait_for to stop it.", "wait timeout"),
        (ENGLISH, "The economy grew quickly.", "economic growth"),
    ],
)
def test_finds_the_passage_far_from_the_start(filler: str, answer: str, query: str) -> None:
    text = f"# 主題\n\n{filler}## 細節\n\n{answer}\n\n{filler}"
    found = find_passages(text, query, PAGE_CHARS)
    assert answer in found and len(found) <= PAGE_CHARS
    assert found.startswith("〔開頭〕\n# 主題")
    assert f"  細節：{text.index('## 細節')}" in found  # 章節標題附上位置
    offset = int(found.split("〔offset=")[1].split("，")[0])
    assert text[offset:].startswith("## 細節")


@pytest.mark.parametrize(
    ("text", "query", "found"),
    [
        ("在2026年使用Python開發", "Python", True),
        ("在2026年使用Python開發", "2026", True),
        ("新的iPhone上市", "iphone", True),
        ("第12026號", "2026", False),
        ("concatenate兩個字串", "cat", False),
        ("用MyPython開發", "Python", False),
    ],
)
def test_latin_words_next_to_chinese(text: str, query: str, found: bool) -> None:
    """中文文章的英文與數字前後常常沒有空格。"""
    assert (scores([text, "今天天氣很好"], query)[0] > 0) is found


def test_nothing_matches() -> None:
    assert find_passages(FILLER, "量子電腦", PAGE_CHARS) == ""
    assert find_passages(FILLER, "？", PAGE_CHARS) == ""


def test_code_comments_are_not_headings() -> None:
    code = "# 計算總和\ntotal = sum(values)\n\n"
    found = find_passages(f"## 範例\n\n{code}{FILLER}柯基犬", "柯基犬", PAGE_CHARS)
    assert "範例：0" in found and "計算總和：" not in found


@pytest.mark.parametrize(
    ("query", "found"),
    [("WHO 建議", True), ("IT 薪資", True), ("Who is it", False), ("What IS the", False)],
)
def test_acronyms_are_not_question_words(query: str, found: bool) -> None:
    text = "The WHO said what the IT team is doing"
    assert (scores([text, "今天天氣很好"], query)[0] > 0) is found


def test_pdf_passages_say_which_page() -> None:
    pages = "".join(f"〔第 {n} 頁〕\n{FILLER[:3000]}\n" for n in range(1, 6))
    found = find_passages(f"{pages}〔第 6 頁〕\n違約金是一萬元。\n{FILLER}", "違約金", PAGE_CHARS)
    assert "，第 6 頁〕\n〔第 6 頁〕\n違約金是一萬元。" in found


def test_many_headings_keep_only_the_top_levels() -> None:
    text = "".join(f"## 第 {n} 章\n\n### 很長的小節標題 {n}\n\n內文\n\n" for n in range(90))
    found = find_passages(text + FILLER + "柯基犬", "柯基犬", PAGE_CHARS)
    assert "第 89 章：" in found and "很長的小節標題 89：" not in found


def test_brief_skips_what_comes_before_the_article() -> None:
    """一次搜尋放好幾頁時篇幅很小：從大標題開始給，前面的選單和日期不要。"""
    head = "# 柯基犬 - 新聞網\n\n柯基犬專區\n\n# 柯基犬走失\n\n記者報導。\n\n"
    text = f"{head}{FILLER}## 後續\n\n柯基犬三天後找到了。\n\n{FILLER}"
    found = find_passages(text, "柯基犬", 1600, brief=True)
    assert found.startswith("〔開頭〕\n# 柯基犬走失\n\n記者報導。") and len(found) <= 1600
    assert "柯基犬三天後找到了。" in found and "柯基犬專區" not in found


def test_related_links_do_not_replace_the_article() -> None:
    """新聞底下的「延伸閱讀」標題裡關鍵字很多，會擠掉正文（#626）。"""
    related = [f"柯基犬走失第 {n} 年，柯基犬飼主還在找走失的柯基犬" for n in range(8)]
    lists = "#柯基犬#走失\n\n" + "\n\n2026-01-02\n\n".join(related) + "\n\n"
    text = f"{FILLER * 2}## 經過\n\n柯基犬昨天跑出門。\n\n{FILLER * 2}## 其他\n\n{lists}{FILLER}"
    assert "柯基犬走失第" in find_passages(text, "柯基犬 走失", 1200, brief=True)
    found = find_passages(text, "柯基犬 走失", 1200, brief=True, links=set(related))
    assert "柯基犬昨天跑出門。" in found and "柯基犬走失第" not in found
    # 整頁都是連結的首頁照樣找得到
    index = "".join(f"第 {n} 則新聞的標題在這裡\n\n" for n in range(300)) + "柯基犬走失三年\n"
    lines = set(index.splitlines())
    assert "柯基犬走失三年" in find_passages(index, "柯基犬", 1200, brief=True, links=lines)


async def test_read_part() -> None:
    text = FILLER * 3 + "女王養了柯基犬。"
    found, note = await read_part(text, 0, "柯基犬")
    assert "女王養了柯基犬。" in found and "只有開頭和相關的段落" in note
    # 找不到時給開頭，讓模型換個說法
    page, note = await read_part(text, 0, "量子電腦")
    assert page == text[:PAGE_CHARS] and "找不到相關的段落" in note
    # 接著讀時照順序，短的內容整份給
    assert (await read_part(text, 100, "柯基犬"))[0] == text[100 : 100 + PAGE_CHARS]
    assert await read_part("短的內容", 0, "柯基犬") == ("短的內容", "")


def test_hostile_pages_stay_fast() -> None:
    """每個標題都各自算一段時要一分鐘以上。"""
    query = "".join(chr(0x4E00 + n) for n in range(MAX_FIND_CHARS))
    start = time.perf_counter()
    find_passages("# 標題\n\n" * 500_000, query, PAGE_CHARS)
    find_passages(f"{query[:9]}\n" * 200_000, query, PAGE_CHARS, links={query[:9]})
    assert time.perf_counter() - start < 20
