"""Language strategies shared by both graphs. No client-supplied strategy or API key."""

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter
from typing import Literal

import httpx

Strategy = Literal["rules", "model", "hybrid"]


class ModelFailure(RuntimeError):
    """A strict strategy could not produce an accepted prediction."""


@dataclass(frozen=True)
class Language:
    strategy: Strategy
    api_key: str = field(default="", repr=False)
    model: str = "deepseek-flash"
    observe: Callable[[dict], None] | None = None

    def __post_init__(self):
        if self.strategy not in ("rules", "model", "hybrid"):
            raise ValueError("Unknown language strategy")
        if self.strategy != "rules" and not self.api_key.strip():
            raise ValueError("Set AFTERSALES_DEEPSEEK_API_KEY for model or hybrid")

    @classmethod
    def configured(cls, strategy: Strategy | None = None, observe=None):
        key = os.getenv("AFTERSALES_DEEPSEEK_API_KEY", "").strip()
        selected = strategy or ("hybrid" if key else "rules")
        return cls(
            selected,
            key if selected != "rules" else "",
            os.getenv("AFTERSALES_DEEPSEEK_MODEL", "deepseek-flash"),
            observe,
        )

    def predict[T](
        self, task: str, message: str, prompt: str, parse: Callable[[str], T]
    ) -> T | None:
        if self.strategy == "rules":
            return None
        start = perf_counter()
        event = {"task": task, "tokens": None, "fallback": False}
        try:
            response = httpx.post(
                "https://api.deepseek.com/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model,
                    "response_format": {"type": "json_object"},
                    "thinking": {"type": "disabled"},
                    "max_tokens": 400,
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": message},
                    ],
                },
                timeout=8.0,
            )
            event["http_status"] = response.status_code
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and isinstance(payload.get("usage"), dict):
                tokens = payload["usage"].get("total_tokens")
                if type(tokens) is int and tokens >= 0:
                    event["tokens"] = tokens
            return parse(payload["choices"][0]["message"]["content"])
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            # Never put prompts, credentials, raw model outputs or provider errors in reports.
            event["error"] = type(exc).__name__
            if self.strategy == "model":
                raise ModelFailure(event["error"]) from None
            event["fallback"] = True
            return None
        finally:
            if self.observe:
                event["latency_ms"] = round((perf_counter() - start) * 1000, 2)
                self.observe(event)
