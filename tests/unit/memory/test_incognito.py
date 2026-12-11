"""`/無痕` 與「預設開啟無痕」（10 §3、§6.2）。"""

from shield_ai.memory.incognito import Incognito


def test_toggle_without_default() -> None:
    incognito = Incognito()
    assert 1 not in incognito
    assert incognito.toggle(1) is True and 1 in incognito
    assert incognito.toggle(1) is False and 1 not in incognito


def test_default_on_and_temporary_off() -> None:
    incognito = Incognito([1])
    assert 1 in incognito and 2 not in incognito
    assert incognito.toggle(1) is False and 1 not in incognito  # 用 /無痕 暫時關掉
    # 改了預設：立刻照新的預設
    incognito.set_default(1, True)
    assert 1 in incognito
    incognito.set_default(1, False)
    assert 1 not in incognito
    assert "1" not in incognito
