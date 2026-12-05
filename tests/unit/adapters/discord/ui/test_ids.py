import pytest

from shield_ai.adapters.discord.ui import ids
from shield_ai.adapters.discord.ui.ids import CustomId, decode, encode


def test_round_trip() -> None:
    custom_id = encode("ask", "7f3a9c", "q1=opt2")
    assert custom_id == "sa:1:ask:7f3a9c:q1=opt2"
    assert decode(custom_id) == CustomId(action="ask", session_id="7f3a9c", param="q1=opt2")


@pytest.mark.parametrize(
    ("raw", "action", "param"),
    [
        ("sa:1:ask:7f3a9c:q1=opt2", "ask", "q1=opt2"),
        ("sa:1:approve:7f3a9c:once", "approve", "once"),
        ("sa:1:task:7f3a9c:pause", "task", "pause"),
        ("sa:1:task:7f3a9c:", "task", ""),
    ],
)
def test_decode_doc_examples(raw: str, action: str, param: str) -> None:
    parsed = decode(raw)
    assert parsed is not None
    assert (parsed.action, parsed.session_id, parsed.param) == (action, "7f3a9c", param)
    assert not parsed.expired


def test_old_version_is_expired() -> None:
    parsed = decode("sa:0:task:7f3a9c:pause")
    assert parsed is not None
    assert parsed.expired


@pytest.mark.parametrize(
    "raw",
    ["", "ping", "sa:1:ask", "sa:x:ask:s:p", "sa:1::s:p", "sa:1:ask:s:p:extra", "xx:1:ask:s:p"],
)
def test_decode_rejects_foreign_ids(raw: str) -> None:
    assert decode(raw) is None


@pytest.mark.parametrize(
    ("action", "session_id", "param"),
    [("a:b", "s", ""), ("ask", "s:1", ""), ("ask", "s", "x:y"), ("", "s", ""), ("ask", "", "")],
)
def test_encode_rejects_bad_fields(action: str, session_id: str, param: str) -> None:
    with pytest.raises(ValueError):
        encode(action, session_id, param)


def test_encode_rejects_too_long() -> None:
    head = len("sa:1:ask:s:")
    assert len(encode("ask", "s", "x" * (ids.MAX_LENGTH - head))) == ids.MAX_LENGTH
    with pytest.raises(ValueError):
        encode("ask", "s", "x" * (ids.MAX_LENGTH - head + 1))
