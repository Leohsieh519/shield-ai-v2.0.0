"""裡面的行程：執行網頁的程式，沒有網路、不讀檔案（除了開始時載入自己的 JS）。

標準輸入輸出用一行一個 JSON 和外面溝通。用法由 browse.py 決定，不要直接執行。
"""

import json
import re
import resource
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

HERE = Path(__file__).resolve().parent
VIRTUAL_MS = 8000
"""計時器最多快轉到第幾毫秒。"""

ENGINE, DOM, HEAP_MB, SECONDS = sys.argv[1], sys.argv[2], int(sys.argv[3]), float(sys.argv[4])
sys.path += sys.argv[6:]  # 主機上引擎解壓縮在哪裡（-I 會忽略 PYTHONPATH）


class NativeQuickJS:
    """quickjs-ng 的 C 擴充；沒有模組載入器，所以模組要先改寫成函式。"""

    modules = False

    def __init__(self) -> None:
        import quickjs

        self.ctx = quickjs.Context()
        self.ctx.set_memory_limit(HEAP_MB * 1024 * 1024)
        self.ctx.set_max_stack_size(4 * 1024 * 1024)
        self.ctx.set_time_limit(SECONDS)
        self.error = quickjs.JSException

    def limit(self, seconds: float) -> None:
        self.ctx.set_time_limit(seconds)

    def eval(self, code: str) -> object:
        return self.ctx.eval(code)

    def call(self, name: str, *args: object) -> object:
        return self.ctx.get(name)(*args)

    def jobs(self) -> None:
        while True:
            try:
                if not self.ctx.execute_pending_job():
                    return
            except self.error:
                continue

    def heap_mb(self) -> float:
        return self.ctx.memory()["memory_used_size"] / 1e6


class WasmQuickJS:
    """quickjs-rs：同一個引擎編成 WebAssembly，多一層隔離，支援模組。"""

    modules = True

    def __init__(self) -> None:
        import quickjs_rs

        self.rt = quickjs_rs.Runtime(memory_limit=HEAP_MB * 1024 * 1024)
        self.ctx = self.rt.new_context(timeout=SECONDS)
        self.error = quickjs_rs.QuickJSError
        self.no_value = quickjs_rs.MarshalError

    def eval(self, code: str) -> object:
        # 這個套件一律用嚴格模式執行；一般網頁程式不是，所以改由 JS 自己 eval
        try:
            return self.ctx.eval(f"(0,eval)({json.dumps(code)})")
        except self.no_value:  # 結果是函式之類的東西，帶不出來，但程式已經跑完
            return None

    def call(self, name: str, *args: object) -> object:
        return self.ctx.eval(f"{name}({','.join(json.dumps(a) for a in args)})")

    def jobs(self) -> None:
        import asyncio

        async def drain() -> None:
            await self.ctx.eval_async("0")

        asyncio.run(drain())

    def heap_mb(self) -> float:
        return 0.0


class V8:
    """mini-racer：Chrome 用的引擎。"""

    modules = False

    def __init__(self) -> None:
        import py_mini_racer

        self.ctx = py_mini_racer.MiniRacer()
        self.ctx.set_hard_memory_limit(HEAP_MB * 1024 * 1024)
        self.error = Exception

    def eval(self, code: str) -> object:
        return self.ctx.eval(code, timeout_sec=SECONDS)

    def call(self, name: str, *args: object) -> object:
        return self.eval(f"{name}({','.join(json.dumps(a) for a in args)})")

    def jobs(self) -> None:
        self.ctx.eval("0")

    def heap_mb(self) -> float:
        return 0.0


# ── 把 ES 模組改寫成函式（壓縮過的打包檔適用；不處理互相循環引用的變數）──
_STR = r"""(?:"([^"\n]+)"|'([^'\n]+)')"""
_START = r"(?:(?<=^)|(?<=[;}\n/]))\s*"
_IMPORT = re.compile(_START + r"import\s*(?:([\w$*{][^;\"'()]*?)\s*from\s*)?" + _STR + r"\s*;?")
_FROM = re.compile(_START + r"export\s*(\*(?:\s*as\s+[\w$]+)?|\{[^}]*\})\s*from\s*" + _STR + ";?")
_NAMES = re.compile(_START + r"export\s*\{([^}]*)\}\s*;?")
_DECL = re.compile(_START + r"export\s+(?=(?:async\s+)?(?:const|let|var|function|class)\b)")
_DEFAULT = re.compile(_START + r"export\s+default\s*")
_PAIR = re.compile(r"([\w$]+|\"[^\"]+\")(?:\s+as\s+([\w$]+|\"[^\"]+\"))?")


def rewrite(code: str, url: str) -> tuple[str, list[str]]:
    """回傳（函式內容，要先載入的模組網址）。"""
    needs: list[str] = []
    head: list[str] = []

    def dep(spec: str) -> str:
        full = urljoin(url, spec)
        if full not in needs:
            needs.append(full)
        return f"__req({json.dumps(full)})"

    def on_import(m: re.Match) -> str:
        source = dep(m[2] or m[3])
        names = (m[1] or "").strip()
        if names:
            star = re.search(r"\*\s*as\s+([\w$]+)", names)
            if star:
                head.append(f"const {star[1]}={source};")
            braces = re.search(r"\{([^}]*)\}", names)
            if braces and braces[1].strip():
                pairs = [f"{a}:{b or a}" for a, b in _PAIR.findall(braces[1])]
                head.append(f"const {{{','.join(pairs)}}}={source};")
            default = re.match(r"([\w$]+)", names)
            if default:
                head.append(f"const {default[1]}={source}.default;")
        return ";"

    def on_from(m: re.Match) -> str:
        source = dep(m[2] or m[3])
        what = m[1]
        if what.startswith("{"):
            for a, b in _PAIR.findall(what[1:-1]):
                name = json.dumps((b or a).strip('"'))
                head.append(f"__exp({{{name}:()=>{source}[{json.dumps(a.strip(chr(34)))}]}});")
        elif " as " in what:
            head.append(f"__exp({{{what.split()[-1]}:()=>{source}}});")
        else:
            head.append(f"__all({source});")
        return ";"

    def on_names(m: re.Match) -> str:
        head.append("__exp({%s});" % ",".join(f"{b or a}:()=>{a}" for a, b in _PAIR.findall(m[1])))
        return ";"

    code = _IMPORT.sub(on_import, code)
    code = _FROM.sub(on_from, code)
    code = _NAMES.sub(on_names, code)
    for m in _DECL.finditer(code):
        rest = code[m.end() : m.end() + 200]
        name = re.match(r"(?:async\s+)?(?:const|let|var|class|function\s*\*?)\s*([\w$]+)", rest)
        if name:
            head.append(f"__exp({{{name[1]}:()=>{name[1]}}});")
    code = _DECL.sub(";", code)
    code = _DEFAULT.sub(";__m.default=", code)
    here = json.dumps(url)
    code = re.sub(r"(?<![\w$.])import\s*\(", f"__import({here},", code)
    code = re.sub(r"(?<![\w$.])import\.meta\b", f"({{url:{here},env:{{}}}})", code)
    return "".join(head) + "\n" + code, needs


LOADER = """
globalThis.__mods = new Map();
globalThis.__define = (u, f) => __mods.set(u, { f, m: Object.create(null), p: null });
globalThis.__req = (u) => { const x = __mods.get(u); if (!x) throw new Error('模組沒載入：' + u); return x.m; };
globalThis.__run = (u, deps) => { const x = __mods.get(u); if (x.p) return x.p;
  const exp = (o) => { for (const k of Object.keys(o)) Object.defineProperty(x.m, k, { get: o[k], enumerable: true, configurable: true }); };
  const all = (o) => { for (const k of Object.keys(o)) if (k !== 'default' && !(k in x.m)) Object.defineProperty(x.m, k, { get: () => o[k], enumerable: true, configurable: true }); };
  return x.p = x.f(__req, exp, all, x.m); };
globalThis.__wants = [];
globalThis.__import = (base, u) => new Promise((ok, bad) => { __wants.push({ url: new URL(u, base).href, ok, bad }); });
globalThis.__go = async (order) => { for (const u of order) await __run(u); };
"""


def main() -> None:
    engine = {"quickjs": NativeQuickJS, "wasm": WasmQuickJS, "v8": V8}[ENGINE]()
    if DOM == "own":
        engine.eval((HERE / "dom.js").read_text("utf-8"))
    else:
        engine.eval(Path(sys.argv[5]).read_text("utf-8"))
    engine.eval((HERE / "env.js").read_text("utf-8"))
    engine.eval(LOADER)
    if ENGINE == "quickjs":
        # 需要的檔案都載入了：從這裡開始不能再開檔案或網路連線，也不能寫檔（降了就升不回來）
        resource.setrlimit(resource.RLIMIT_NOFILE, (0, 0))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    ready = resource.getrusage(resource.RUSAGE_SELF)

    def ask(message: dict) -> dict:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()
        return json.loads(sys.stdin.readline())

    page = ask({"ready": ready.ru_maxrss, "cpu": ready.ru_utime + ready.ru_stime})
    deadline = time.monotonic() + SECONDS
    failures: list[str] = []
    best, best_size = "", 0
    sources: dict[str, str | None] = {}
    known: dict[str, list[str]] = {}

    def attempt(code: str, name: str) -> bool:
        try:
            if "RegExp.$" in code:
                engine.eval("__legacy_regexp()")
            engine.eval(code)
            return True
        except Exception as exc:
            failures.append(f"{name.rsplit('/', 1)[-1][:60]}：{str(exc)[:400]}")
            return False

    def load(urls: list[str]) -> None:
        missing = [u for u in dict.fromkeys(urls) if u not in sources]
        if missing:
            sources.update(ask({"scripts": missing})["sources"])

    def run_module(url: str, code: str | None = None) -> bool:
        """載入整棵相依的模組，照順序執行。"""
        if code is not None:
            sources[url] = code
        order: list[str] = []
        level = [url]
        while level:
            load(level)
            found: list[str] = []
            for one in level:
                if one in known:
                    continue
                text = sources.get(one)
                body, known[one] = rewrite(text or "", one)
                sources[one] = ""
                args = "__req,__exp,__all,__m"
                if not attempt(
                    f"__define({json.dumps(one)},async({args})=>{{'use strict';{body}\n}})", one
                ):
                    attempt(f"__define({json.dumps(one)},async()=>{{}})", one)
                found += known[one]
            level = [u for u in dict.fromkeys(found) if u not in known]
        seen: set[str] = set()

        def visit(one: str) -> None:
            if one in seen:
                return
            seen.add(one)
            for need in known.get(one, []):
                visit(need)
            order.append(one)

        visit(url)
        ok = attempt(f"__go({json.dumps(order)}).catch(__host.error)", url)
        engine.jobs()
        return ok

    try:
        engine.call(
            "__host_boot", page["html"], page["url"], page["agent"], json.dumps(page["cookies"])
        )
        inline = 0
        best, best_size, looked = "", 0, time.monotonic()
        while time.monotonic() < deadline:
            if ENGINE == "quickjs":  # 單一段程式卡住時，也不能超過這一頁剩下的時間
                engine.limit(max(0.2, deadline - time.monotonic()))
            engine.jobs()
            wants = json.loads(engine.eval("JSON.stringify(__wants.map(w=>w.url))"))
            if wants:
                engine.eval("globalThis.__now=__wants.splice(0);0")
                load(wants)
                for i, url in enumerate(wants):
                    if sources.get(url) is None:
                        engine.eval(f"__now[{i}].bad(new Error('載不到模組'));0")
                        continue
                    run_module(url)
                    engine.eval(
                        f"__run({json.dumps(url)}).then(()=>__now[{i}].ok(__req({json.dumps(url)})),__now[{i}].bad);0"
                    )
                    engine.jobs()
                continue
            step = json.loads(engine.eval(f"__host.next({VIRTUAL_MS})"))
            scripts = step["scripts"]
            load([s["url"] for s in scripts if s["code"] is None])
            for s in scripts:
                if time.monotonic() > deadline:
                    break
                code = s["code"] if s["code"] is not None else sources.get(s["url"])
                name = s["url"]
                if not name:
                    inline += 1
                    name = f"{page['url']}#inline{inline}"
                engine.eval(f"__host.begin({s['id']});0")
                ok = code is not None and (
                    run_module(name, code) if s["module"] else attempt(code, name)
                )
                engine.eval(f"__host.end({s['id']},{json.dumps(code is None)});0")
                if not s["module"]:
                    sources[s["url"]] = sources.get(s["url"]) and None
                    sources.pop(s["url"], None)
                engine.jobs()
                del ok
            if step["requests"] or (step["waiting"] and not scripts and not step.get("more")):
                # 網頁畫到一半記憶體用完時，框架會把整頁清空，所以隨時留一份最完整的
                if time.monotonic() - looked > 0.5:
                    looked = time.monotonic()
                    size = engine.eval("__host.size()")
                    if size > best_size:
                        best, best_size = engine.eval("__host.html()"), size
                got = ask({"requests": step["requests"]})
                for reply in got["replies"]:
                    engine.call("__host_reply", reply["id"], json.dumps(reply))
                    engine.jobs()
                continue
            if not scripts and not step.get("more"):
                break
        else:
            failures.append(f"到了 {SECONDS:.0f} 秒的時間預算，交出目前的內容")
    except Exception as exc:
        failures.append(f"中止：{type(exc).__name__}：{str(exc)[:300]}")
    out = {"html": "", "report": {}, "failures": failures}
    if ENGINE == "quickjs":
        engine.limit(5.0)
        engine.ctx.set_memory_limit((HEAP_MB + 40) * 1024 * 1024)  # 用完了也要能交出目前的內容
    try:
        out["html"] = engine.eval("__host.html()")
        if engine.eval("__host.size()") < best_size * 0.7:
            out["html"] = best
            failures.append("最後內容變少，改用過程中的快照")
        out["report"] = json.loads(engine.eval("__host.report()"))
        out["heap_mb"] = engine.heap_mb()
    except Exception as exc:
        failures.append(f"讀不出結果：{type(exc).__name__}：{str(exc)[:200]}")
    used = resource.getrusage(resource.RUSAGE_SELF)
    out["cpu"] = used.ru_utime + used.ru_stime
    out["rss"] = used.ru_maxrss
    sys.stdout.write(json.dumps({"done": out}) + "\n")
    sys.stdout.flush()


main()
