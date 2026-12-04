import pytest

from shield_ai import __version__
from shield_ai.__main__ import main


def test_main_prints_version(capsys: pytest.CaptureFixture[str]) -> None:
    main()
    assert __version__ in capsys.readouterr().out
