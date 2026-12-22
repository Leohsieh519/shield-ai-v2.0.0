"""Word 與 PowerPoint 的公式（Office Math，`m:oMath`）寫成一行文字。

例如 `x=(-b±√(b^2-4ac))/(2a)`。
"""

from xml.etree.ElementTree import Element

MATH = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
EQUATION = f"{MATH}oMath"


def _join(elements: list[Element]) -> str:
    return "".join(equation(element) for element in elements)


def _group(text: str) -> str:
    """不只一個數或一個字母時加括號，分子、分母和次方才看得出範圍；本來就有括號的不重複加。"""
    if len(text) <= 1 or text.isdecimal():
        return text
    if text[0] == "(" and text[-1] == ")" and "(" not in text[1:-1] and ")" not in text[1:-1]:
        return text
    return f"({text})"


def _property(element: Element, name: str, default: str) -> str:
    """`m:naryPr/m:chr` 這類設定；有寫但沒有值代表空字串。"""
    found = element.find(f"{MATH}{element.tag.removeprefix(MATH)}Pr/{MATH}{name}")
    return default if found is None else found.get(f"{MATH}val", "")


def equation(element: Element) -> str:
    """公式（或公式的一部分）→ 一行文字。不認得的結構照順序接起來，不會漏掉內容。"""
    kind = element.tag.removeprefix(MATH)
    if kind == "t":
        return element.text or ""

    def part(name: str) -> str:
        found = element.find(f"{MATH}{name}")
        return "" if found is None else _join(list(found))

    sub, sup = part("sub"), part("sup")
    scripts = (f"_{_group(sub)}" if sub else "") + (f"^{_group(sup)}" if sup else "")
    if kind == "f":
        return f"{_group(part('num'))}/{_group(part('den'))}"
    if kind in ("sSup", "sSub", "sSubSup"):
        return _group(part("e")) + scripts
    if kind == "sPre":
        return scripts + _group(part("e"))
    if kind == "rad":
        degree = part("deg")
        return (f"{_group(degree)}√" if degree else "√") + _group(part("e"))
    if kind == "nary":
        return f"{_property(element, 'chr', '∫')}{scripts} {part('e')}"
    if kind == "limLow":
        return f"{part('e')}_{_group(part('lim'))} "
    if kind == "limUpp":
        return f"{part('e')}^{_group(part('lim'))} "
    if kind == "func":
        return f"{part('fName').strip()} {_group(part('e'))}"
    if kind == "d":
        inner = _property(element, "sepChr", "|").join(
            _join(list(e)) for e in element.findall(f"{MATH}e")
        )
        return _property(element, "begChr", "(") + inner + _property(element, "endChr", ")")
    if kind == "m":
        rows = ([_join(list(e)) for e in row] for row in element.findall(f"{MATH}mr"))
        return "; ".join(", ".join(row) for row in rows)
    if kind == "eqArr":
        return "; ".join(_join(list(e)) for e in element.findall(f"{MATH}e"))
    return _join(list(element))
