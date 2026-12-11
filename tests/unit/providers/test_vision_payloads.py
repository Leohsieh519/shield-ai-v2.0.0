"""`Message.images`：五個適配器各自把圖片轉成自家格式（05 §1.2、12 §1、#127）。"""

import base64
from typing import Any

from shield_ai.providers.adapters import anthropic, gemini, openai_chat, openai_responses
from shield_ai.providers.adapters.openai_chat import XAIChatProvider
from shield_ai.providers.base import ChatRequest, ImagePart, Message

PNG = ImagePart("image/png", b"\x89PNG fake")
B64 = base64.b64encode(b"\x89PNG fake").decode()
URI = f"data:image/png;base64,{B64}"


def request(*messages: Message) -> ChatRequest:
    return ChatRequest(model="m", messages=messages)


def test_image_part_repr_hides_data() -> None:
    assert "PNG fake" not in repr(PNG) and "image/png" in repr(PNG)
    assert PNG.data_uri() == URI


def test_no_images_payload_is_unchanged() -> None:
    plain = request(Message("user", "你好"))
    assert openai_chat.build_payload(plain)["messages"] == [{"role": "user", "content": "你好"}]
    assert openai_responses.build_payload(plain)["input"] == [{"role": "user", "content": "你好"}]
    assert anthropic.build_payload(plain)["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "你好"}]}
    ]
    assert gemini.build_payload(plain)["contents"] == [
        {"role": "user", "parts": [{"text": "你好"}]}
    ]


def test_openai_chat_and_xai_use_image_url() -> None:
    req = request(Message("user", "這是什麼", images=(PNG,)))
    expected = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "這是什麼"},
                {"type": "image_url", "image_url": {"url": URI}},
            ],
        }
    ]
    assert openai_chat.build_payload(req)["messages"] == expected
    xai: Any = XAIChatProvider.__new__(XAIChatProvider)
    assert xai._payload(req)["messages"] == expected


def test_openai_chat_image_only() -> None:
    req = request(Message("user", "", images=(PNG,)))
    content = openai_chat.build_payload(req)["messages"][0]["content"]
    assert content == [{"type": "image_url", "image_url": {"url": URI}}]


def test_anthropic_puts_images_before_text() -> None:
    req = request(Message("user", "這是什麼", images=(PNG, PNG)))
    blocks = anthropic.build_payload(req)["messages"][0]["content"]
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": B64}}
    assert blocks == [image, image, {"type": "text", "text": "這是什麼"}]
    # 只有圖片時不送空字串的 text 區塊（會被拒絕）
    only = anthropic.build_payload(request(Message("user", "", images=(PNG,))))
    assert only["messages"][0]["content"] == [image]


def test_gemini_uses_inline_data() -> None:
    req = request(Message("user", "這是什麼", images=(PNG,)))
    parts = gemini.build_payload(req)["contents"][0]["parts"]
    assert parts == [{"text": "這是什麼"}, {"inlineData": {"mimeType": "image/png", "data": B64}}]


def test_openai_responses_uses_input_image() -> None:
    req = request(Message("user", "這是什麼", images=(PNG,)))
    assert openai_responses.build_payload(req)["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "這是什麼"},
                {"type": "input_image", "image_url": URI},
            ],
        }
    ]
