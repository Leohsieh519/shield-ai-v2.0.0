"""電子郵件附件（#522）。"""

from email import policy
from email.message import EmailMessage

import pytest

from shield_ai.inputs.files import to_input_file

HEAD = b"From: a@example.com\r\nMIME-Version: 1.0\r\n"
SUBJECT = "會議改到週五下午三點，請大家準時參加並攜帶資料"


def _mail() -> EmailMessage:
    message = EmailMessage()
    message["From"] = "王小明 <a@example.com>"
    message["To"] = "b@example.com"
    message["Date"] = "Wed, 23 Dec 2026 10:00:00 +0800"
    message["Subject"] = SUBJECT
    message.set_content("大家好，\n會議改到週五。")
    return message


@pytest.mark.parametrize("line_ending", [policy.default, policy.SMTP])
def test_mail_is_decoded(line_ending: policy.EmailPolicy) -> None:
    message = _mail()
    message.add_alternative("<p>大家好</p>", subtype="html")
    message.add_attachment(b"x" * 99, maintype="application", subtype="pdf", filename="議程.pdf")
    file = to_input_file(1, "a.eml", message.as_bytes(policy=line_ending))
    assert (file.kind, file.label) == ("text", "電子郵件")
    assert file.text == (
        "寄件者：王小明 <a@example.com>\n收件者：b@example.com\n"
        f"日期：Wed, 23 Dec 2026 10:00:00 +0800\n主旨：{SUBJECT}\n\n"
        "大家好，\n會議改到週五。\n\n〔郵件附件，沒有讀取〕議程.pdf"
    )


def test_html_only_mail() -> None:
    message = _mail()
    message.set_content("<p>週五見</p>", subtype="html")
    assert to_input_file(1, "a.eml", message.as_bytes()).text.endswith("<p>週五見</p>")


@pytest.mark.parametrize("charset", [b"; charset=big5", b"; charset=unknown", b""])
def test_mail_charsets(charset: bytes) -> None:
    data = HEAD + b"Content-Type: text/plain" + charset + b"\r\n\r\n" + "宏碁的".encode("cp950")
    assert to_input_file(1, "a.eml", data).text == "寄件者：a@example.com\n\n宏碁的"


@pytest.mark.parametrize(
    "data",
    [
        b"MIME-Version: 1.0\nx: y\n\nhi",  # 沒有寄件者
        b"From: a@example.com\nTo: b\n\nMIME-Version: 1.0",  # 只是提到標頭的文字
        HEAD.replace(b"\r", b"") + b"Content-Type: multipart/mixed; boundary=x\n\nbroken",
    ],
)
def test_other_text_is_kept_as_is(data: bytes) -> None:
    file = to_input_file(1, "a.txt", data)
    assert (file.text, file.label) == (data.decode(), "")
