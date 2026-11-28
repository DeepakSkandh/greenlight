"""LLM layer reliability: fallback, native function calls, degradation, breaker, retry rounds. No network."""
import json
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from greenlight.llm.client import LLM, LLMCancelled, LLMError, ModelRef
from greenlight.planner.loop import Action
from greenlight.planner.tools import PLANNER_FUNCTIONS


class Reply(BaseModel):
    tool: str
    args: dict = {}


class APITimeoutError(Exception):
    pass


class BadRequestError(Exception):
    status_code = 400


def text_resp(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=None))],
                           usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))


def call_resp(name, arguments):
    call = SimpleNamespace(function=SimpleNamespace(name=name, arguments=arguments))
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[call]))],
                           usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))


class FakeClient:
    """Plays back a script: each item is a response or an exception. Records the kwargs it saw."""

    def __init__(self, script):
        self.script = list(script)
        self.seen = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.seen.append(kw)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make_llm(clients, **kw):
    llm = LLM(chains={"planner": [ModelRef("gemini", "g"), ModelRef("groq", "q")]}, round_pause_s=0, pacing=0, **kw)
    llm._client = lambda provider: clients.get(provider)
    return llm


OK = json.dumps({"tool": "show_diff", "args": {}})


def test_groq_native_function_call_becomes_an_action():
    gem = FakeClient([APITimeoutError("slow")])
    groq = FakeClient([call_resp("read_file", json.dumps(
        {"thought": "look at the code", "path": "acme_invoices/paginate.py", "start": 1, "end": 20}))])
    res = make_llm({"gemini": gem, "groq": groq}).call("planner", [], Action, functions=PLANNER_FUNCTIONS)
    a = res.value
    assert res.model == "q" and a.tool == "read_file" and a.thought == "look at the code"
    assert a.args == {"path": "acme_invoices/paginate.py", "start": 1, "end": 20}
    assert groq.seen[0]["tool_choice"] == "auto" and len(groq.seen[0]["tools"]) == len(PLANNER_FUNCTIONS)
    assert gem.seen[0]["reasoning_effort"] == "low" and "tools" not in gem.seen[0]


def test_respond_function_used_when_no_functions_given():
    groq = FakeClient([call_resp("respond", OK)])
    res = make_llm({"groq": groq}).call("planner", [], Reply)
    assert res.value.tool == "show_diff"
    assert groq.seen[0]["tool_choice"]["function"]["name"] == "respond"


def test_rejected_optional_setting_is_dropped_and_same_model_retried():
    gem = FakeClient([BadRequestError("unknown field reasoning_effort"), text_resp(OK)])
    llm = make_llm({"gemini": gem})
    res = llm.call("planner", [], Reply)
    assert res.model == "g" and "gemini" in llm._no_extra
    assert "reasoning_effort" not in gem.seen[1]


def test_groq_400_does_not_drop_function_mode():
    groq = FakeClient([BadRequestError("tool call validation failed")] * 2)
    llm = make_llm({"groq": groq})
    with pytest.raises(LLMError):
        llm.call("planner", [], Reply)
    assert all("tools" in kw for kw in groq.seen)    # function mode is never dropped for Groq


def test_invalid_reply_gets_one_repair_retry():
    gem = FakeClient([text_resp("I think the bug is in paginate"), text_resp(OK)])
    res = make_llm({"gemini": gem}).call("planner", [], Reply)
    assert res.value.tool == "show_diff" and len(gem.seen) == 2


def test_circuit_breaker_benches_a_failing_model():
    gem = FakeClient([APITimeoutError("1"), APITimeoutError("2")])
    groq = FakeClient([call_resp("respond", OK)] * 4)
    llm = make_llm({"gemini": gem, "groq": groq})
    for _ in range(4):
        assert llm.call("planner", [], Reply).model == "q"
    assert len(gem.seen) == 2          # after 2 strikes gemini sat out calls 3 and 4


def test_second_round_after_everything_fails():
    gem = FakeClient([APITimeoutError("x"), text_resp(OK)])
    groq = FakeClient([APITimeoutError("y")])
    assert make_llm({"gemini": gem, "groq": groq}).call("planner", [], Reply).model == "g"


def test_all_rounds_fail_raises_cleanly():
    gem = FakeClient([APITimeoutError("x")] * 2)
    groq = FakeClient([APITimeoutError("y")] * 2)
    with pytest.raises(LLMError):
        make_llm({"gemini": gem, "groq": groq}).call("planner", [], Reply)


def test_kill_switch_cancels_during_pause():
    flag = {"stop": False}
    gem = FakeClient([APITimeoutError("x")])
    llm = make_llm({"gemini": gem}, should_stop=lambda: flag["stop"])
    llm.round_pause_s = 5
    llm.emit = lambda t, p=None: flag.update(stop=True) if t == "llm.retry_round" else None
    with pytest.raises(LLMCancelled):
        llm.call("planner", [], Reply)


class RateLimitError(Exception):
    status_code = 429


def test_rate_limit_waits_and_retries_the_same_model():
    events = []
    gem = FakeClient([RateLimitError("Rate limit reached. Please try again in 1.5s"), text_resp(OK)])
    llm = make_llm({"gemini": gem}, emit=lambda t, p=None: events.append((t, p)))
    res = llm.call("planner", [], Reply)
    assert res.model == "g" and len(gem.seen) == 2
    assert ("llm.rate_limited", {"model": "g", "wait_s": 0.0}) in events     # pacing=0 in tests


def test_retry_after_parsing():
    from greenlight.llm.client import _retry_after
    assert _retry_after(Exception("Please try again in 7.5s")) == 7.5
    assert _retry_after(Exception('"retryDelay": "12s"')) == 12.0
    assert _retry_after(Exception("try again in 250ms")) == 1.0
    assert _retry_after(Exception("slow down")) == 10.0


def test_persistent_rate_limit_benches_the_model_for_longer():
    from greenlight.llm.client import QUOTA_COOLDOWN
    gem = FakeClient([RateLimitError("quota"), RateLimitError("quota still")])
    groq = FakeClient([call_resp("respond", OK)] * 3)
    llm = make_llm({"gemini": gem, "groq": groq})
    for _ in range(3):
        assert llm.call("planner", [], Reply).model == "q"
    assert len(gem.seen) == 2                       # waited once, then benched; not retried on calls 2 and 3
    assert llm._cooldown[ModelRef("gemini", "g")] == QUOTA_COOLDOWN - 2


def test_default_chain_has_independent_quotas():
    from greenlight.llm.client import default_chains
    planner = [(r.provider, r.model) for r in default_chains()["planner"]]
    assert ("gemini", "gemini-3.5-flash-lite") in planner and ("groq", "openai/gpt-oss-120b") in planner
    assert planner.index(("gemini", "gemini-3.5-flash-lite")) < planner.index(("groq", "openai/gpt-oss-120b"))
    assert planner[0][0] == "runcrate"          # used first only when RUNCRATE_API_KEY is set


def test_invalid_reply_is_diagnosable_from_the_trace():
    from types import SimpleNamespace as NS
    from greenlight.llm.client import LLM, ModelRef
    from pydantic import BaseModel

    class R(BaseModel):
        tool: str

    bad = NS(choices=[NS(message=NS(content="", tool_calls=None, reasoning_content="thinking..."),
                         finish_reason="length")], usage=NS(prompt_tokens=10, completion_tokens=4096))
    client = NS(chat=NS(completions=NS(create=lambda **kw: bad)))
    events = []
    llm = LLM(chains={"planner": [ModelRef("runcrate", "m")]}, pacing=0, rounds=1,
              emit=lambda t, p=None: events.append((t, p)))
    llm._client = lambda provider: client
    try:
        llm.call("planner", [], R)
    except Exception:
        pass
    inv = [p for t, p in events if t == "llm.invalid"][0]
    assert inv["finish_reason"] == "length" and inv["content_chars"] == 0 and inv["reasoning_chars"] == 11


def test_deepseek_markup_tool_call_is_understood():
    from greenlight.llm.client import parse_markup_call

    text = ("I'll read the function first.\n<｜DSML｜ calls>\n<｜DSML｜ invoke name=\"read_file\">\n"
            "<｜DSML｜ parameter name=\"path\" string=\"true\">more_itertools/more.py</｜DSML｜ parameter>\n"
            "<｜DSML｜ parameter name=\"start\" string=\"false\">4270</｜DSML｜ parameter>\n"
            "<｜DSML｜ parameter name=\"end\" string=\"false\">4290</｜DSML｜ parameter>\n</｜DSML｜ invoke>\n</｜DSML｜ calls>")
    a = parse_markup_call(text)
    assert a == {"thought": "I'll read the function first.", "tool": "read_file",
                 "args": {"path": "more_itertools/more.py", "start": 4270, "end": 4290}}
    assert parse_markup_call('{"tool": "finish"}') is None
    assert parse_markup_call('<｜DSML｜ invoke name="search_code", "pattern": "x') is None     # malformed: fall back
