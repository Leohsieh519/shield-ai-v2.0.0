"""查多深分級評測的計分與請求（#597）。評測本身打真實 API，不在 CI 跑；這裡確認沒算錯。"""

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer


def _load_run() -> ModuleType:
    path = Path(__file__).with_name("run.py")
    spec = importlib.util.spec_from_file_location("depth_eval_run", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


run = _load_run()


def _sample(kind: str = "look", **extra: object):
    raw = {"id": "t", "kind": kind, "text": "幫我查", "expect": [], **extra}
    return run.tool_eval.parse(raw)


def _nouls(search: float, research: float) -> dict[str, object]:
    return {"search": {"noul": search}, "research": {"noul": research}}


def test_tier_from_each_question_style():
    assert run.tier({"choice_zh": {"choice": "deep"}}, "choice_zh") == "deep"
    assert run.tier(_nouls(0.1, 0.2), "two_nouls") == "direct"
    assert run.tier(_nouls(0.9, 0.2), "two_nouls") == "look"
    assert run.tier(_nouls(0.9, 0.8), "two_nouls") == "deep"


@pytest.mark.parametrize("answers", [{}, {"choice_zh": "deep"}, {"choice_zh": {"choice": "其他"}}])
def test_unreadable_answers_are_not_guessed(answers: dict[str, object]):
    assert run.tier(answers, "choice_zh") is None
    assert run.tier(answers, "two_nouls") is None


def test_state_includes_earlier_turns():
    s = _sample(text="再詳細一點", earlier=[["鄭和是誰", "明朝的航海家"]])
    assert run.state(s) == "使用者：鄭和是誰\n助理：明朝的航海家\n使用者：再詳細一點"


def test_question_ids_are_accepted_by_the_api():
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]+", q) for q in run.QUESTIONS)


def test_every_tier_has_questions():
    lines = run.tool_eval.SAMPLES.read_text("utf-8").splitlines()
    kinds = {json.loads(line)["kind"] for line in lines if line}
    assert set(run.TIERS) <= kinds


def test_report_counts_per_tier_and_lists_mistakes():
    right = run.Judged(_sample("deep"), {"choice_zh": {"choice": "deep"}}, 1.0)
    wrong = run.Judged(_sample("avoid", text="早安"), {"choice_zh": {"choice": "look"}}, 1.0)
    text = run.report([right, wrong])
    assert "| choice_zh | 0/1 | 0/0 | 1/1 | 1/2 |" in text
    assert "direct → look　早安" in text


async def test_judge_retries_when_busy_and_never_shows_the_key(monkeypatch):
    seen = []

    async def handle(request: web.Request) -> web.Response:
        seen.append((request.headers["Authorization"], await request.json()))
        if len(seen) == 1:
            return web.json_response({}, status=429)
        return web.json_response({"answers": {"choice_zh": {"choice": "look"}}})

    async def no_wait(_: float) -> None:
        return None

    monkeypatch.setattr(run.asyncio, "sleep", no_wait)
    app = web.Application()
    app.router.add_post("/v1/judge", handle)
    async with TestServer(app) as server, ClientSession() as http:
        target = run.tool_eval.Target("o", "oracle", str(server.make_url("/v1")), "K")
        got = await run.judge(http, target, "secret", _sample())
    assert run.tier(got.answers, "choice_zh") == "look" and got.error is None
    assert len(seen) == 2 and seen[0][0] == "Bearer secret"
    assert seen[0][1]["model"] == "oracle" and set(seen[0][1]["questions"]) == set(run.QUESTIONS)
