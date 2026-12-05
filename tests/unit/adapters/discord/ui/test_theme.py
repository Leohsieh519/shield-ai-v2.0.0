from shield_ai.adapters.discord.ui.theme import STATE_STYLES, TaskState


def test_every_state_has_icon_color_and_label() -> None:
    assert set(STATE_STYLES) == set(TaskState)
    for style in STATE_STYLES.values():
        assert style.icon
        assert style.label
        assert 0 <= style.color <= 0xFFFFFF


def test_icons_are_distinct() -> None:
    # 顏色只是輔助，靠圖示和文字就要分得出狀態（07 §4.2）。
    icons = [style.icon for style in STATE_STYLES.values()]
    assert len(set(icons)) == len(icons)
