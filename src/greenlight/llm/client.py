"""LLM layer: OpenAI-compatible providers, a fallback chain per role, schema-validated replies.

Reliability features:
- per-call timeout, then the next model in the chain
- per-provider request style: Gemini gets low reasoning effort; Groq's gpt-oss gets real native
  function declarations (it is trained to call functions, so its calls become our actions)
- if a provider rejects an optional setting (HTTP 400), drop it for that provider and retry
- circuit breaker: a model that fails twice in a row sits out the next 5 calls
- one repair retry when a reply is not valid JSON for the schema
- if every model fails, pause and run the whole chain once more (ignoring the breaker)
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Generic, TypeVar

from pydantic import BaseModel, ValidationError

from greenlight.config import PROVIDERS

T = TypeVar("T", bound=BaseModel)
Emit = Callable[..., Any]

STYLES: dict[str, dict[str, Any]] = {
    # min_interval: seconds between calls to one provider, so free tiers are not hit in bursts
    "gemini": {"tools": False, "extra": {"reasoning_effort": "low"}, "timeout": 20, "min_interval": 4.0},
    "groq": {"tools": True, "extra": {}, "min_interval": 2.0},
    "runcrate": {"tools": False, "extra": {}, "min_interval": 2.0},
    "nim": {"tools": False, "extra": {}, "min_interval": 1.0},
}
QUOTA_COOLDOWN = 15       # calls a model sits out when it is still rate-limited after waiting
MAX_RATE_WAIT_S = 30
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="greenlight-llm")
BREAKER_STRIKES = 2       # consecutive failures before a model is benched
BREAKER_COOLDOWN = 5      # calls a benched model sits out


@dataclass(frozen=True)
class ModelRef:
    provider: str
    model: str


def default_chains() -> dict[str, list[ModelRef]]:
    # Separate free quotas, best first. Optional providers are skipped when their key is not set.
    planner = [
        ModelRef("runcrate", PROVIDERS["runcrate"].model), # optional: RUNCRATE_API_KEY (fastest in our bench)
        ModelRef("gemini", PROVIDERS["gemini"].model),     # gemini-3.6-flash via .env
        ModelRef("gemini", "gemini-3.5-flash-lite"),       # same key, its own per-model quota
        ModelRef("groq", "openai/gpt-oss-120b"),
        ModelRef("gemini", "gemini-3.8-flash"),
        ModelRef("nim", PROVIDERS["nim"].model),           # optional: NVIDIA_API_KEY
    ]
    reader = [ModelRef("groq", PROVIDERS["groq"].model), ModelRef("gemini", "gemini-3.5-flash-lite")]

    def dedupe(refs: list[ModelRef]) -> list[ModelRef]:
        seen: set[ModelRef] = set()
        out: list[ModelRef] = []
        for r in refs:
            if r not in seen:
                seen.add(r)
                out.append(r)
        return out

    return {"planner": dedupe(planner), "reader": dedupe(reader)}


class LLMError(RuntimeError):
    pass


class LLMCancelled(LLMError):
    pass


class LLMBudgetExceeded(LLMError):
    pass


@dataclass
class LLMResult(Generic[T]):
    value: T
    model: str
    tokens_in: int
    tokens_out: int
    latency_s: float
    fallbacks: int


def extract_json(text: str) -> Any:
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    if start == -1:
        raise ValueError("no JSON object in reply")
    try:
        obj, _ = json.JSONDecoder().raw_decode(text, start)   # first complete object; ignore anything after it
    except json.JSONDecodeError:
        end = text.rfind("}")
        if end <= start:
            raise ValueError("no complete JSON object in reply") from None
        obj = json.loads(text[start:end + 1])
    return obj


_BAR = "[\uff5c|]"                                  # DeepSeek writes a fullwidth bar: <｜DSML｜ ...>
_INVOKE = re.compile(rf"<{_BAR}DSML{_BAR}\s*invoke\s+name=\"([A-Za-z_][\w]*)\"\s*>(.*?)(?:</{_BAR}DSML{_BAR}\s*invoke>|$)", re.S)
_PARAM = re.compile(rf"<{_BAR}DSML{_BAR}\s*parameter\s+name=\"([A-Za-z_][\w]*)\"[^>]*>(.*?)</{_BAR}DSML{_BAR}\s*parameter>", re.S)


def parse_markup_call(text: str) -> dict | None:
    """DeepSeek sometimes answers in its native tool-call markup instead of JSON. Read the first call.

    Returns {"thought", "tool", "args"} or None if the text has no well-formed call. Values that parse as
    JSON (numbers, lists) are decoded; everything else stays a string. The gate checks the result as usual.
    """
    m = _INVOKE.search(text or "")
    if not m:
        return None
    args: dict[str, Any] = {}
    for name, raw in _PARAM.findall(m.group(2)):
        value = raw.strip("\n")
        try:
            decoded = json.loads(value)
            args[name] = decoded if not isinstance(decoded, str) else value
        except ValueError:
            args[name] = value
    thought = args.pop("thought", "") or text[:m.start()].split("<")[0].strip()
    return {"thought": str(thought)[:1400], "tool": m.group(1), "args": args}


def _is_bad_request(e: Exception) -> bool:
    return type(e).__name__ == "BadRequestError" or getattr(e, "status_code", None) == 400


def _reply_info(resp: Any) -> dict[str, Any]:
    """What the model actually sent back, so an invalid reply can be diagnosed from the trace alone."""
    choice = resp.choices[0] if getattr(resp, "choices", None) else None
    msg = getattr(choice, "message", None)
    content = (getattr(msg, "content", None) or "") if msg else ""
    reasoning = (getattr(msg, "reasoning_content", None) or getattr(msg, "reasoning", None) or "") if msg else ""
    return {"finish_reason": getattr(choice, "finish_reason", None), "content_chars": len(content),
            "reasoning_chars": len(str(reasoning)), "excerpt": content[:300]}


def _is_rate_limit(e: Exception) -> bool:
    return type(e).__name__ == "RateLimitError" or getattr(e, "status_code", None) == 429


def _retry_after(e: Exception) -> float:
    """Seconds the provider asked us to wait: Retry-After header, or the hint in the error text."""
    resp = getattr(e, "response", None)
    headers = getattr(resp, "headers", None) or {}
    try:
        value = headers.get("retry-after") if hasattr(headers, "get") else None
        if value:
            return min(float(value), MAX_RATE_WAIT_S)
    except (TypeError, ValueError):
        pass
    m = re.search(r"(?:try again in|retryDelay\W+|retry in)\s*([\d.]+)\s*(ms|s)?", str(e), re.I)
    if m:
        secs = float(m.group(1)) / (1000 if (m.group(2) or "").lower() == "ms" else 1)
        return min(max(secs, 1.0), MAX_RATE_WAIT_S)
    return 10.0


class LLM:
    def __init__(self, emit: Emit | None = None, timeout_s: float = 45, token_budget: int = 400_000,
                 should_stop: Callable[[], bool] | None = None,
                 chains: dict[str, list[ModelRef]] | None = None,
                 rounds: int = 2, round_pause_s: float = 8, pacing: float = 1.0) -> None:
        self.emit = emit or (lambda *a, **k: None)
        self.timeout_s = timeout_s
        self.token_budget = token_budget
        self.should_stop = should_stop or (lambda: False)
        self.chains = chains or default_chains()
        self.rounds, self.round_pause_s = rounds, round_pause_s
        self.tokens_used = 0
        self._clients: dict[str, Any] = {}
        self._no_extra: set[str] = set()       # providers that rejected their optional settings
        self._strikes: dict[ModelRef, int] = {}
        self._cooldown: dict[ModelRef, int] = {}
        self._last_call: dict[str, float] = {}
        self.pacing = pacing                    # 0 disables spacing (tests)

    # ---------- plumbing ----------
    def _client(self, provider: str) -> Any | None:
        p = PROVIDERS[provider]
        if not p.api_key:
            return None
        if provider not in self._clients:
            from openai import OpenAI

            self._clients[provider] = OpenAI(base_url=p.base_url, api_key=p.api_key,
                                             timeout=self.timeout_s, max_retries=0)
        return self._clients[provider]

    def _kwargs(self, provider: str, schema: type[BaseModel], functions: list[dict] | None) -> dict[str, Any]:
        style = STYLES.get(provider, {})
        kw: dict[str, Any] = {} if provider in self._no_extra else dict(style.get("extra", {}))
        if style.get("tools"):
            if functions:
                kw["tools"], kw["tool_choice"] = functions, "auto"     # "required" makes gpt-oss 400 on final answers
            else:
                kw["tools"] = [{"type": "function", "function": {
                    "name": "respond", "description": "Return your reply as the arguments of this function.",
                    "parameters": schema.model_json_schema()}}]
                kw["tool_choice"] = {"type": "function", "function": {"name": "respond"}}
        return kw

    def _check(self) -> None:
        if self.should_stop():
            raise LLMCancelled("run was stopped")
        if self.tokens_used >= self.token_budget:
            raise LLMBudgetExceeded(f"token budget {self.token_budget} used up")

    def _pause(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self._check()
            time.sleep(min(0.25, max(0.0, end - time.monotonic())))

    def _space(self, provider: str) -> None:
        gap = STYLES.get(provider, {}).get("min_interval", 0) * self.pacing
        wait = self._last_call.get(provider, 0.0) + gap - time.monotonic()
        if wait > 0:
            self._pause(wait)
        self._last_call[provider] = time.monotonic()

    def _request(self, client: Any, ref: ModelRef, kwargs: dict) -> Any:
        """Make the HTTP call in a worker thread and poll the stop flag, so a kill does not wait for it.
        An abandoned call finishes in the background and its result is thrown away."""
        future = _POOL.submit(client.chat.completions.create, **kwargs)
        while True:
            try:
                return future.result(timeout=0.1)
            except TimeoutError:
                if self.should_stop():
                    future.cancel()
                    self.emit("llm.cancelled", {"model": ref.model, "reason": "kill switch: call abandoned"})
                    raise LLMCancelled("run was stopped during an LLM call") from None

    def _record(self, ref: ModelRef, ok: bool, quota: bool = False) -> None:
        if ok:
            self._strikes[ref] = 0
            return
        if quota:     # still rate-limited after waiting: the quota is likely used up, bench it for longer
            self._strikes[ref] = 0
            self._cooldown[ref] = QUOTA_COOLDOWN
            self.emit("llm.circuit_open", {"model": ref.model, "sits_out_calls": QUOTA_COOLDOWN,
                                           "reason": "rate-limited after waiting"})
            return
        self._strikes[ref] = self._strikes.get(ref, 0) + 1
        if self._strikes[ref] >= BREAKER_STRIKES:
            self._strikes[ref] = 0
            self._cooldown[ref] = BREAKER_COOLDOWN
            self.emit("llm.circuit_open", {"model": ref.model, "sits_out_calls": BREAKER_COOLDOWN})

    # ---------- public ----------
    def call(self, role: str, messages: list[dict], schema: type[T],
             functions: list[dict] | None = None) -> LLMResult[T]:
        benched = {ref for ref, n in self._cooldown.items() if n > 0}
        for ref in benched:
            self._cooldown[ref] -= 1
        last, fallbacks = "no model with a key", 0
        for rnd in range(self.rounds):
            if rnd:
                self.emit("llm.retry_round", {"role": role, "round": rnd + 1, "pause_s": self.round_pause_s})
                self._pause(self.round_pause_s)
            for ref in self.chains[role]:
                if rnd == 0 and ref in benched:
                    continue
                client = self._client(ref.provider)
                if client is None:
                    continue
                result = self._try_model(client, ref, role, list(messages), schema, functions)
                if isinstance(result, LLMResult):
                    self._record(ref, True)
                    result.fallbacks = fallbacks
                    return result
                self._record(ref, False, quota=result.endswith("RateLimitError"))
                last = result
                fallbacks += 1
                self.emit("llm.fallback", {"role": role, "from": ref.model, "reason": last})
        raise LLMError(f"all models failed for {role}: {last}")

    def _try_model(self, client: Any, ref: ModelRef, role: str, msgs: list[dict], schema: type[T],
                   functions: list[dict] | None) -> LLMResult[T] | str:
        """Returns an LLMResult on success, or a short reason string on failure."""
        repaired = dropped_extra = waited = False
        while True:
            self._check()
            self._space(ref.provider)
            kw = self._kwargs(ref.provider, schema, functions)
            t0 = time.perf_counter()
            try:
                timeout = STYLES.get(ref.provider, {}).get("timeout", self.timeout_s)
                resp = self._request(client, ref, dict(model=ref.model, messages=msgs, temperature=0,
                                                       timeout=timeout, **kw))
            except LLMCancelled:
                raise
            except Exception as e:  # noqa: BLE001 - timeouts, 429, 5xx, 400
                self.emit("llm.error", {"role": role, "model": ref.model,
                                        "error": f"{type(e).__name__}: {str(e)[:200]}"})
                if _is_rate_limit(e) and not waited:
                    wait = _retry_after(e) * (self.pacing or 0)
                    waited = True
                    self.emit("llm.rate_limited", {"model": ref.model, "wait_s": round(wait, 1)})
                    self._pause(wait)
                    continue
                extra = STYLES.get(ref.provider, {}).get("extra")
                if _is_bad_request(e) and extra and ref.provider not in self._no_extra and not dropped_extra:
                    self._no_extra.add(ref.provider)
                    dropped_extra = True
                    self.emit("llm.degrade", {"provider": ref.provider, "dropped": sorted(extra)})
                    continue
                return f"{ref.model}: {type(e).__name__}"
            dt = time.perf_counter() - t0
            usage = getattr(resp, "usage", None)
            tin = getattr(usage, "prompt_tokens", 0) or 0
            tout = getattr(usage, "completion_tokens", 0) or 0
            self.tokens_used += tin + tout
            try:
                value, via, text = self._parse(resp, functions)
                self.emit("llm.call", {"role": role, "model": ref.model, "tokens_in": tin, "tokens_out": tout,
                                       "latency_s": round(dt, 2), "via": via, "reply": text[:1500]})
                return LLMResult(schema.model_validate(value), ref.model, tin, tout, dt, 0)
            except (ValueError, ValidationError) as e:
                self.emit("llm.invalid", {"role": role, "model": ref.model, "error": str(e)[:300],
                                          "tokens_out": tout, **_reply_info(resp)})
                if repaired:
                    return f"{ref.model}: invalid reply"
                repaired = True
                hint = ("Call exactly one of the functions. If the tests pass, call finish."
                        if functions else "Reply again in the required format.")
                msgs = msgs + [{"role": "user", "content": f"Your last reply was invalid ({str(e)[:200]}). {hint}"}]

    @staticmethod
    def _parse(resp: Any, functions: list[dict] | None) -> tuple[Any, str, str]:
        msg = resp.choices[0].message if resp.choices else None
        if msg is None:
            raise ValueError("empty reply")
        calls = getattr(msg, "tool_calls", None)
        if calls:
            name, raw = calls[0].function.name, calls[0].function.arguments or "{}"
            if name == "respond" or not functions:
                return extract_json(raw), "tool", raw
            args = json.loads(raw)
            if not isinstance(args, dict):
                raise ValueError("function arguments must be an object")
            thought = str(args.pop("thought", "") or msg.content or "")[:1400]
            return {"thought": thought, "tool": name, "args": args}, "native", raw
        text = msg.content or ""
        markup = parse_markup_call(text)
        if markup is not None:
            return markup, "markup", text
        return extract_json(text), "text", text
