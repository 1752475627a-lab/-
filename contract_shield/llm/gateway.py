"""LLM Gateway：角色化路由 + record/replay 磁带（v0.2 §6.2）。

- 所有请求响应按 (role, model, prompt_hash, seed) 落盘缓存；
- replay 模式下命中缓存直接返回，全程零外网依赖；
- 没有真实 provider 时自动走内置 DeterministicProvider，保证离线可跑。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

__all__ = ["LLMRequest", "LLMResponse", "Cassette", "Gateway", "TokenBudgetExceeded"]

Role = Literal["red_team", "attributor", "patcher", "extractor", "judge"]


class TokenBudgetExceeded(RuntimeError):
    pass


@dataclass
class LLMRequest:
    role: str
    prompt: str
    model: str = "offline-stub"
    seed: int = 7
    meta: dict[str, Any] = field(default_factory=dict)

    def key(self) -> str:
        digest = hashlib.sha256(self.prompt.encode("utf-8")).hexdigest()[:24]
        return f"{self.role}|{self.model}|{digest}|{self.seed}"


@dataclass
class LLMResponse:
    text: str
    json_payload: dict[str, Any] | None = None
    tokens: int = 0
    cached: bool = False


class Cassette:
    """磁带：JSONL 形式的 record/replay 存储。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._data: dict[str, dict[str, Any]] = {}
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                self._data[item["key"]] = item

    def get(self, key: str) -> LLMResponse | None:
        item = self._data.get(key)
        if item is None:
            return None
        return LLMResponse(
            text=item["text"], json_payload=item.get("json_payload"),
            tokens=item.get("tokens", 0), cached=True,
        )

    def put(self, req: LLMRequest, resp: LLMResponse) -> None:
        item = {
            "key": req.key(), "role": req.role, "model": req.model,
            "seed": req.seed, "text": resp.text,
            "json_payload": resp.json_payload, "tokens": resp.tokens,
        }
        self._data[req.key()] = item
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")

    def __len__(self) -> int:
        return len(self._data)


Provider = Callable[[LLMRequest], LLMResponse]


class Gateway:
    """统一路由 gateway；mode=auto 时优先读磁带，未命中再调 provider。"""

    def __init__(
        self,
        cassette: Cassette | None = None,
        provider: Provider | None = None,
        mode: Literal["auto", "live", "replay"] = "auto",
        token_limit: int = 200_000,
    ):
        self.cassette = cassette
        self.provider = provider
        self.mode = mode
        self.token_limit = token_limit
        self.tokens_used = 0
        self.network_calls = 0

    def complete(self, req: LLMRequest) -> LLMResponse:
        if self.mode != "live" and self.cassette is not None:
            hit = self.cassette.get(req.key())
            if hit is not None:
                self.tokens_used += hit.tokens
                return hit
        if self.mode == "replay":
            raise KeyError(f"replay 模式下缺少磁带记录: {req.key()}")

        if self.tokens_used >= self.token_limit:
            raise TokenBudgetExceeded(f"预算用尽: {self.tokens_used}/{self.token_limit}")
        if self.provider is None:
            from .offline import offline_provider

            self.provider = offline_provider

        self.network_calls += 1
        resp = self.provider(req)
        self.tokens_used += resp.tokens
        if self.cassette is not None:
            self.cassette.put(req, resp)
        return resp
