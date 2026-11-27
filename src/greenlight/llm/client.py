"""LLM layer: OpenAI-compatible providers, a fallback chain per role, schema-validated replies."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Generic, TypeVar

from openai import OpenAI
from pydantic import BaseModel, ValidationError

from greenlight.config import PROVIDERS

T = TypeVar("T", bound=BaseModel)
Emit = Callable[..., Any]


@dataclass(frozen=True)
class ModelRef:
    provider: str
    model: str


def default_chains() -> dict[str, list[ModelRef]]:
    planner = [
        ModelRef("gemini", PROVIDERS["gemini"].model),     # gemini-3.6-flash via .env
        ModelRef("groq", "openai/gpt-oss-120b"),
        ModelRef("gemini", "gemini-3.8-flash"),
        ModelRef("nim", PROVIDERS["nim"].model),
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
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in reply")
    return json.loads(text[start:end + 1])


class LLM:
    def __init__(self, emit: Emit | None = None, timeout_s: float = 45, token_budget: int = 400_000,
                 should_stop: Callable[[], bool] | None = None,
                 chains: dict[str, list[ModelRef]] | None = None) -> None:
        self.emit = emit or (lambda *a, **k: None)
        self.timeout_s = timeout_s
        self.token_budget = token_budget
        self.should_stop = should_stop or (lambda: False)
        self.chains = chains or default_chains()
        self.tokens_used = 0
        self._clients: dict[str, OpenAI] = {}

    def _client(self, provider: str) -> OpenAI | None:
        p = PROVIDERS[provider]
        if not p.api_key:
            return None
        if provider not in self._clients:
            self._clients[provider] = OpenAI(base_url=p.base_url, api_key=p.api_key,
                                             timeout=self.timeout_s, max_retries=0)
        return self._clients[provider]

    def call(self, role: str, messages: list[dict], schema: type[T]) -> LLMResult[T]:
        last, fallbacks = "no model with a key", 0
        for ref in self.chains[role]:
            client = self._client(ref.provider)
            if client is None:
                continue
            msgs = list(messages)
            for _attempt in range(2):                      # 2nd attempt = repair an invalid reply
                if self.should_stop():
                    raise LLMCancelled("run was stopped")
                if self.tokens_used >= self.token_budget:
                    raise LLMBudgetExceeded(f"token budget {self.token_budget} used up")
                t0 = time.perf_counter()
                try:
                    resp = client.chat.completions.create(model=ref.model, messages=msgs, temperature=0)
                except Exception as e:  # noqa: BLE001 - timeouts, 429, 5xx: move to the next model
                    last = f"{ref.model}: {type(e).__name__}"
                    self.emit("llm.error", {"role": role, "model": ref.model,
                                            "error": f"{type(e).__name__}: {str(e)[:200]}"})
                    break
                dt = time.perf_counter() - t0
                usage = getattr(resp, "usage", None)
                tin = getattr(usage, "prompt_tokens", 0) or 0
                tout = getattr(usage, "completion_tokens", 0) or 0
                self.tokens_used += tin + tout
                text = (resp.choices[0].message.content or "") if resp.choices else ""
                self.emit("llm.call", {"role": role, "model": ref.model, "tokens_in": tin, "tokens_out": tout,
                                       "latency_s": round(dt, 2), "reply": text[:1500]})
                try:
                    value = schema.model_validate(extract_json(text))
                    return LLMResult(value, ref.model, tin, tout, dt, fallbacks)
                except (ValueError, ValidationError) as e:
                    last = f"{ref.model}: invalid reply"
                    self.emit("llm.invalid", {"role": role, "model": ref.model, "error": str(e)[:300]})
                    msgs = msgs + [
                        {"role": "assistant", "content": text[:4000]},
                        {"role": "user", "content": f"That reply was invalid ({str(e)[:300]}). "
                                                    "Reply again with ONE JSON object only, in the required format."},
                    ]
            fallbacks += 1
            self.emit("llm.fallback", {"role": role, "from": ref.model, "reason": last})
        raise LLMError(f"all models failed for {role}: {last}")
