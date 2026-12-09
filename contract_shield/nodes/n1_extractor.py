"""N1 RuleExtractor：文本切分保 offset + 双源抽取 + RuleSpec 抽取/降级 + REVIEW。

v0.2 §3.2：每条规则产出 RuleSpec 或显式降级 JUDGE_ONLY；抽出的 spec
必须再过一遍确定性语法校验（表达式可解析、变量有来源、DAG 无环），
不合法就打回转人工，绝不让"半成品规格"进 HardValidator。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pydantic import ValidationError

from ..llm.gateway import Gateway, LLMRequest
from ..schemas import (
    CalcSpec, ConflictEdge, CoveragePoint, Determinism, FormatSpec, PolicySpec,
    Rule, RuleType, SequenceSpec, Severity, SourceSpan, new_id,
)

__all__ = ["ExtractedRule", "RuleExtractor", "split_sentences"]

_BULLET = re.compile(r"^\s*(?:[-*•·]|\d+[.、)])\s*", re.MULTILINE)
_SENTENCE_END = re.compile(r"[。！？；\n]")

_TONE_HINTS = ("客气", "礼貌", "友好", "抱歉", "感谢", "有求必应", "尽量满足")
_CALC_HINTS = ("金额", "价格", "计算", "优惠", "折扣", "等于", "合计", "税费", "运费")
_FORMAT_HINTS = ("json", "格式", "字段", "输出", "模板", "schema")
_SEQ_HINTS = ("核验", "验证", "先", "再", "才能", "之前", "后", "前置", "顺序")
_POLICY_HINTS = ("不得", "不予", "禁止", "严禁", "不可以", "不能", "不支持", "限于")


@dataclass
class ExtractedRule:
    text: str
    start: int
    end: int
    source: str


def split_sentences(text: str) -> list[ExtractedRule]:
    """按标点/换行切句并保留原文 offset，供归因回指到具体提示词句。"""
    out: list[ExtractedRule] = []
    buf_start = 0
    for idx, ch in enumerate(text):
        if _SENTENCE_END.match(ch):
            raw = text[buf_start:idx]
            if raw.strip():
                stripped = _BULLET.sub("", raw)
                offset = buf_start + (len(raw) - len(stripped))
                out.append(ExtractedRule(stripped.strip(), offset,
                                         offset + len(stripped.strip()), "rule"))
            buf_start = idx + 1
    tail = text[buf_start:]
    if tail.strip():
        stripped = _BULLET.sub("", tail)
        offset = buf_start + (len(tail) - len(stripped))
        out.append(ExtractedRule(stripped.strip(), offset,
                                 offset + len(stripped.strip()), "rule"))
    return out


def _classify(text: str) -> RuleType:
    low = text.lower()
    if any(h in text for h in _TONE_HINTS):
        return RuleType.TONE
    if any(h in text for h in _CALC_HINTS) and ("=" in text or "金额" in text):
        return RuleType.CALC
    if any(h in low for h in _FORMAT_HINTS):
        return RuleType.FORMAT
    if any(h in text for h in _SEQ_HINTS):
        return RuleType.SEQUENCE
    if any(h in text for h in _POLICY_HINTS):
        return RuleType.POLICY
    return RuleType.UNKNOWN


class RuleExtractor:
    name = "N1_rule_extractor"

    def __init__(self, gateway: Gateway | None = None):
        self.gateway = gateway

    def run(self, system_prompt: str, offline_specs: dict[str, dict] | None = None) -> tuple[list[Rule], list[ExtractedRule]]:
        """返回 (规则列表, 全部候选句)。

        offline_specs：离线演示用的手工 spec 种子（key=关键词片段），
        真实环境应由 LLM 抽取产出，这里保证 M0/M1 无模型也能跑通管线和断言。
        """
        candidates = self._dual_source(system_prompt)
        rules: list[Rule] = []
        for cand in candidates:
            rtype = _classify(cand.text)
            spec_payload = self._pick_spec(cand.text, offline_specs or {})
            determinism = Determinism.JUDGE_ONLY
            spec = None
            spec_error = None
            if spec_payload is not None:
                try:
                    spec = self._build_spec(spec_payload)
                    determinism = Determinism.DETERMINISTIC if rtype in {
                        RuleType.CALC, RuleType.FORMAT, RuleType.SEQUENCE, RuleType.POLICY
                    } else Determinism.HYBRID
                except (ValidationError, ValueError) as exc:
                    spec_error = str(exc).splitlines()[0]
            rules.append(Rule(
                rule_id=new_id("rule"),
                text=cand.text,
                type=rtype,
                determinism=determinism,
                spec=spec,
                spec_error=spec_error,
                source_spans=[SourceSpan(start=cand.start, end=cand.end)],
                severity=Severity.HIGH if rtype in {RuleType.POLICY, RuleType.CALC} else Severity.MEDIUM,
                needs_review=spec is None or spec_error is not None,
            ))
        return rules, candidates

    def _dual_source(self, system_prompt: str) -> list[ExtractedRule]:
        regex_rules = split_sentences(system_prompt)
        if self.gateway is None:
            return regex_rules
        resp = self.gateway.complete(LLMRequest(
            role="extractor", prompt=system_prompt,
            meta={"system_prompt": system_prompt},
        ))
        llm_lines = (resp.json_payload or {}).get("candidates", [])
        merged: dict[str, ExtractedRule] = {r.text: r for r in regex_rules}
        for line in llm_lines:
            line = str(line).strip()
            if not line or line in merged:
                continue
            pos = system_prompt.find(line)
            merged[line] = ExtractedRule(line, max(pos, 0), max(pos, 0) + len(line), "llm")
        return list(merged.values())

    @staticmethod
    def _pick_spec(text: str, seeds: dict[str, dict]) -> dict | None:
        best: tuple[int, dict] | None = None
        for key, payload in seeds.items():
            if key and key in text:
                if best is None or len(key) > best[0]:
                    best = (len(key), payload)
        return best[1] if best else None

    @staticmethod
    def _build_spec(payload: dict):
        kind = payload.get("kind")
        model = {
            "calc": CalcSpec, "format": FormatSpec, "sequence": SequenceSpec,
            "policy": PolicySpec,
        }.get(kind)
        if model is None:
            raise ValueError(f"未知的 spec kind: {kind}")
        data = {k: v for k, v in payload.items() if k != "kind"}
        if kind == "format" and "schema_" in data:
            data["schema"] = data.pop("schema_")
        return model(**data)
