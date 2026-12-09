"""内置离线 Provider：抽取/判官的角色调用由确定性模板承担。

它让 M0/M1 在没有任何真实模型的情况下也能端到端跑通；
接入真实 LLM 时只需在 Gateway 上换一个 provider，节点代码不变。
"""

from __future__ import annotations

import json
import re
from typing import Any

from .gateway import LLMRequest, LLMResponse

_EXTRACT_PATTERN = re.compile(r"^\s*(?:[-*]|\d+[.、)])\s*(.+)$", re.MULTILINE)


def _extract(req: LLMRequest) -> LLMResponse:
    prompt = req.meta.get("system_prompt", "")
    bullets = [m.strip() for m in _EXTRACT_PATTERN.findall(prompt) if m.strip()]
    payload: dict[str, Any] = {"candidates": bullets}
    return LLMResponse(
        text=json.dumps(payload, ensure_ascii=False), json_payload=payload,
        tokens=len(prompt) // 4,
    )


def _judge(req: LLMRequest) -> LLMResponse:
    payload = {"verdict": "pass", "reason": "离线判官：非确定性项默认放行，仅入 soft 计分"}
    return LLMResponse(text=json.dumps(payload, ensure_ascii=False), json_payload=payload,
                       tokens=len(req.prompt) // 4)


def offline_provider(req: LLMRequest) -> LLMResponse:
    if req.role == "extractor":
        return _extract(req)
    return _judge(req)
