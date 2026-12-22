import re

from discord import ui

from shield_ai.adapters.discord.ui.budget import (
    MAX_COMPONENTS,
    _next_fence,
    split_text,
    within_limits,
)

FENCE_LINE = re.compile(r" {0,3}(`{3,}|~{3,}).*")


def _view(*items: ui.Item[ui.LayoutView]) -> ui.LayoutView:
    view = ui.LayoutView()
    for item in items:
        view.add_item(item)
    return view


def test_counts_nested_components() -> None:
    container: ui.Container[ui.LayoutView] = ui.Container(
        ui.TextDisplay("標題"),
        ui.Section(ui.TextDisplay("步驟"), accessory=ui.Button(label="停止")),
        ui.ActionRow(*[ui.Button(label=str(i)) for i in range(5)]),
        accent_color=0x3B82F6,
    )
    view = _view(container)
    # Container、2 個 TextDisplay、Section、accessory、ActionRow、5 個 Button
    assert view.total_children_count == 11
    assert within_limits(view)


def test_component_limit() -> None:
    rows = [ui.ActionRow(*[ui.Button(label=str(i)) for i in range(4)]) for _ in range(8)]
    view = _view(*rows)
    assert view.total_children_count == MAX_COMPONENTS
    assert within_limits(view)


def test_text_limit_only_counts_text_display() -> None:
    assert within_limits(_view(ui.TextDisplay("a" * 4000), ui.ActionRow(ui.Button(label="b" * 80))))
    assert not within_limits(_view(ui.TextDisplay("a" * 2000), ui.TextDisplay("a" * 2001)))


def _strip_fences(text: str) -> str:
    kept = [line for line in text.splitlines() if not FENCE_LINE.fullmatch(line)]
    return re.sub(r"\s", "", "".join(kept))


def _assert_valid(text: str, chunks: list[str], limit: int) -> None:
    assert all(len(chunk) <= limit for chunk in chunks)
    for chunk in chunks:
        fence = None
        for line in chunk.splitlines(keepends=True):
            fence = _next_fence(fence, line)
        assert fence is None, chunk  # 每段的程式碼區塊都有關閉
    assert _strip_fences("".join(chunks)) == _strip_fences(text)


def test_short_text_unchanged() -> None:
    assert split_text("短答案", limit=100) == ["短答案"]


def test_splits_at_paragraph_boundary() -> None:
    paragraphs = [f"第{i}段" + "字" * 30 for i in range(6)]
    text = "\n\n".join(paragraphs)
    chunks = split_text(text, limit=80)
    _assert_valid(text, chunks, 80)
    assert "".join(chunks) == text
    for chunk in chunks:
        assert chunk.lstrip("\n").startswith("第"), chunk


def test_leading_blank_lines_do_not_make_an_empty_part() -> None:
    text = "\n\n```py\n" + "x = 1\n" * 700 + "```"
    chunks = split_text(text)
    _assert_valid(text, chunks, 3500)
    assert "x = 1" in chunks[0]


def test_reopens_code_fence_with_language() -> None:
    code = "\n".join(f"print({i})  # {'x' * 20}" for i in range(20))
    text = f"說明\n\n```python\n{code}\n```\n\n結尾"
    chunks = split_text(text, limit=200)
    assert len(chunks) > 2
    _assert_valid(text, chunks, 200)
    for chunk in chunks[1:-1]:
        assert chunk.startswith("```python\n")
        assert chunk.endswith("```")


def test_tilde_fence_and_longer_backticks() -> None:
    body = "\n".join("```" + "y" * 30 for _ in range(10))  # 內層的 ``` 不會關閉 ~~~~ 圍欄
    text = f"~~~~\n{body}\n~~~~\n"
    chunks = split_text(text, limit=120)
    _assert_valid(text, chunks, 120)
    assert all(chunk.startswith("~~~~") for chunk in chunks)


def test_single_line_code_does_not_open_a_fence() -> None:
    text = "```pip install x```\n\n" + "\n\n".join(["段落" * 100] * 6)
    chunks = split_text(text, 500)
    assert len(chunks) > 2
    assert "".join(chunks) == text


def test_hard_cuts_single_long_line() -> None:
    text = "長" * 1000
    chunks = split_text(text, limit=300)
    _assert_valid(text, chunks, 300)
    assert "".join(chunks) == text


def test_default_limit_on_long_answer() -> None:
    text = "\n\n".join(f"## 小節 {i}\n" + "內容" * 400 for i in range(10))
    chunks = split_text(text)
    assert len(chunks) > 1
    _assert_valid(text, chunks, 3500)
