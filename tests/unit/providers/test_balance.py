"""#303 額度查詢。以假 HTTP 驗證請求、隔離失敗與金鑰遮罩。"""

import json
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from shield_ai.providers.balance import Balance
from shield_ai.providers.keypool import KeyPool
from shield_ai.safety import netguard


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    session = MagicMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr(netguard, "create_session", lambda: session)
    return session


def response(body: object, status: int = 200) -> MagicMock:
    res = MagicMock(status=status)
    res.__aenter__.return_value = res
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    res.content.iter_chunked.return_value.__aiter__.return_value = [raw[:10], raw[10:]]
    return res


@pytest.mark.parametrize(
    ("vendor", "base", "path", "body", "expected"),
    [
        (
            "deepseek",
            "https://api.deepseek.com",
            "/user/balance",
            {
                "balance_infos": [
                    {"total_balance": "1.03", "currency": "CNY"},
                    {"total_balance": "0.00", "currency": "USD"},
                ]
            },
            [Balance(Decimal("1.03"), "CNY"), Balance(Decimal(0), "USD")],
        ),
        (
            "openrouter",
            "https://openrouter.ai/api/v1",
            "/key",
            {"data": {"limit": 50, "limit_remaining": 4.2, "usage": 200, "limit_reset": "weekly"}},
            [Balance(Decimal("4.2"), "USD", Decimal(50), "每週")],
        ),
        (
            "openrouter",
            "https://openrouter.ai/api/v1",
            "/key",
            {"data": {"limit": None, "usage": 2.3}},
            [Balance(None, "USD", used=Decimal("2.3"))],
        ),
        (
            "aither",
            "https://api.aither.kairolab.lol/v1",
            "/usage",
            {"daily": {"limit": 2, "used": 0.8}, "monthly": {"limit": 20, "remaining": 9}},
            [
                Balance(Decimal("1.2"), "額度", Decimal(2), "每日 UTC 00:00"),
                Balance(Decimal(9), "額度", Decimal(20), "每月 19 日"),
            ],
        ),
    ],
)
async def test_balance(
    http: MagicMock, vendor: str, base: str, path: str, body: object, expected: list[Balance]
) -> None:
    http.get.return_value = response(body)
    pool = KeyPool(["fake-abcd"], name=vendor)
    assert await pool.balances(base) == [("abcd", expected)]
    assert http.get.call_args.args == (base + path,)
    assert http.get.call_args.kwargs["headers"] == {"Authorization": "Bearer fake-abcd"}
    assert http.get.call_args.kwargs["allow_redirects"] is False


async def test_partial_failures_do_not_leak_or_rotate(http: MagicMock) -> None:
    keys = [f"fake-secret-{i:04}" for i in range(7)]
    pool = KeyPool([*keys, keys[0]], name="openrouter")
    pool.report(keys[1], 429)
    http.get.side_effect = [
        response(b"private", 401),
        response(b"private", 302),
        TimeoutError("private"),
        netguard.NetguardError("private"),
        response({"data": {"limit": "private"}}),
        response(b"x" * 65537),
        response({"data": {"limit": 10, "usage": 4}}),
    ]
    with capture_logs() as logs:
        rows = await pool.balances("https://openrouter.ai/api/v1")
    assert rows == [
        ("0000", "HTTP 401"),
        ("0001", "HTTP 302"),
        ("0002", "逾時"),
        ("0003", "連線失敗"),
        ("0004", "回應格式錯誤"),
        ("0005", "回應過大"),
        ("0006", [Balance(Decimal(6), "USD", Decimal(10))]),
    ]
    assert http.get.call_count == len(keys)
    assert pool.acquire() == keys[0]
    assert "private" not in str(logs) and "fake-secret" not in str(logs)


async def test_unsupported_and_wrong_destination(http: MagicMock) -> None:
    assert await KeyPool(["fake"], name="kimi").balances("https://api.moonshot.ai/v1") is None
    pool = KeyPool(["fake"], name="deepseek")
    assert await pool.balances("https://api.deepseek.com.example.org") is None
    assert await KeyPool([], name="deepseek").balances("https://api.deepseek.com") == []
    http.get.assert_not_called()
