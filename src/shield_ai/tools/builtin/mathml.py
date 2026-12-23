"""網頁的公式（MathML）寫成一行文字，例如 `x^2`、`(a+b)/2`；附有 TeX 原始碼時直接用 TeX。"""

import re
from dataclasses import dataclass, field

from shield_ai.inputs.equation import group

MAX_DEPTH = 50
"""再深的結構只接起文字：惡意網頁疊很多層時不能拖慢 bot。"""
_SCRIPTS = {"msup": "^", "mover": "^", "msub": "_", "munder": "_"}
_INVISIBLE = re.compile("[\u2061-\u2064]")
"""「函數作用」「看不見的乘號」等只給排版用的字元。"""


@dataclass(slots=True)
class _Node:
    tag: str
    tex: bool = False
    """這是附在公式裡的 TeX 原始碼。"""
    parts: list[str] = field(default_factory=list)
    """每個子元素一項，次方和分數才分得出哪一個是上面的。"""

    def text(self) -> str:
        parts = self.parts
        if self.tag == "mfrac" and len(parts) == 2:
            return f"{group(parts[0])}/{group(parts[1])}"
        if self.tag in _SCRIPTS and len(parts) == 2:
            return f"{group(parts[0])}{_SCRIPTS[self.tag]}{group(parts[1])}"
        if self.tag in ("msubsup", "munderover") and len(parts) == 3:
            return f"{group(parts[0])}_{group(parts[1])}^{group(parts[2])}"
        if self.tag == "msqrt":
            return "√" + group("".join(parts))
        if self.tag == "mroot" and len(parts) == 2:
            return f"{group(parts[1])}√{group(parts[0])}"
        if self.tag == "mtr":
            return ", ".join(parts)
        if self.tag == "mtable":
            return "; ".join(parts)
        return "".join(parts)


class MathReader:
    """讀一個 `<math>`：網頁的 parser 依序交給它裡面的標籤與文字。"""

    def __init__(self, attrs: list[tuple[str, str | None]]) -> None:
        self._tex = (dict(attrs).get("alttext") or "").strip()
        self._nodes = [_Node("math")]
        self._deeper = 0

    def start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if len(self._nodes) >= MAX_DEPTH:
            self._deeper += 1
            return
        tex = tag == "annotation" and dict(attrs).get("encoding") == "application/x-tex"
        self._nodes.append(_Node(tag, tex))

    def end(self, tag: str) -> None:
        if self._deeper:
            self._deeper -= 1
        elif any(node.tag == tag for node in self._nodes[1:]):
            while self._close() != tag:
                pass

    def _close(self) -> str:
        node = self._nodes.pop()
        if node.tex:
            self._tex = self._tex or node.text()
        elif node.tag not in ("annotation", "annotation-xml"):
            self._nodes[-1].parts.append(node.text())
        return node.tag

    def data(self, text: str) -> None:
        node = self._nodes[-1]
        text = _INVISIBLE.sub("", " ".join(re.split(r"\s+", text)))
        if node.tag != "mtext":  # 其他地方的空白只是原始碼的排版
            text = text.strip()
        if text:
            node.parts.append(text)

    def result(self) -> str:
        while len(self._nodes) > 1:
            self._close()
        return self._tex or self._nodes[0].text()
