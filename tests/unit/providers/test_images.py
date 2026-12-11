"""訊息帶圖片時各適配器的請求格式（#127）。

沒有圖片時的完整請求由各適配器既有的 payload 測試確認不變。
"""

import aiohttp

from shield_ai.providers.adapters import anthropic, gemini, openai_chat, openai_responses
from shield_ai.providers.base import ChatRequest, ImagePart, Message

PNG = ImagePart("image/png", b"\x89PNG")
B64 = "iVBORw=="
URI = f"data:image/png;base64,{B64}"


def request(*images: ImagePart) -> ChatRequest:
    return ChatRequest(model="m", messages=(Message("user", "這是什麼？", images=images),))


def test_image_part_bytes_not_in_repr() -> None:
    part = ImagePart("image/png", b"secret-bytes")
    assert "secret-bytes" not in repr(part)
    assert "secret-bytes" not in repr(Message("user", "hi", images=(part,)))
    assert PNG.base64() == B64 and PNG.data_uri() == URI


def test_openai_chat() -> None:
    message = openai_chat.build_payload(request(PNG))["messages"][0]
    assert message["content"] == [
        {"type": "text", "text": "這是什麼？"},
        {"type": "image_url", "image_url": {"url": URI}},
    ]


def test_anthropic() -> None:
    message = anthropic.build_payload(request(PNG))["messages"][0]
    assert message["content"] == [
        {"type": "text", "text": "這是什麼？"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": B64}},
    ]


def test_gemini() -> None:
    content = gemini.build_payload(request(PNG))["contents"][0]
    assert content["parts"] == [
        {"text": "這是什麼？"},
        {"inlineData": {"mimeType": "image/png", "data": B64}},
    ]


def test_openai_responses() -> None:
    item = openai_responses.build_payload(request(PNG))["input"][0]
    assert item == {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "這是什麼？"},
            {"type": "input_image", "image_url": URI},
        ],
    }


async def test_xai_keeps_images() -> None:
    async with aiohttp.ClientSession() as session:
        provider = openai_chat.XAIChatProvider(session, base_url="https://x", api_key="k")
        message = provider._payload(request(PNG))["messages"][0]
    assert message["content"][1] == {"type": "image_url", "image_url": {"url": URI}}


def test_without_images_payload_unchanged() -> None:
    # 沒有圖片時維持原本的格式（文字直接是字串 / 一個文字區塊）
    assert openai_chat.build_payload(request())["messages"][0]["content"] == "這是什麼？"
    assert anthropic.build_payload(request())["messages"][0]["content"] == [
        {"type": "text", "text": "這是什麼？"}
    ]
    assert gemini.build_payload(request())["contents"][0]["parts"] == [{"text": "這是什麼？"}]
    assert openai_responses.build_payload(request())["input"] == [
        {"role": "user", "content": "這是什麼？"}
    ]
