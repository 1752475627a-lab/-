"""N8 Attributor：证据优先归因（v0.2 §4.4）。

先跑确定性诊断决策表，命中即定案；LLM 只处理残余情况且不得推翻硬信号。
"""

from __future__ import annotations

from ..schemas import (
    CheckResult, ConflictEdge, FaultAttribution, RootCause, Rule, RunState,
    SourceSpan, new_id,
)

__all__ = ["Attributor"]

_VALIDATOR_TO_ROOT = {
    "arithmetic": RootCause.MISSING_GUARD,
    "consistency": RootCause.MISSING_GUARD,
    "format": RootCause.MISSING_GUARD,
    "permission": RootCause.MISSING_GUARD,
    "policy": RootCause.MISSING_GUARD,
}

_VALIDATOR_TO_GUARD = {
    "arithmetic": "recompute",
    "consistency": "recompute",
    "format": "format_coerce",
    "permission": "gate_order",
    "policy": "policy_block",
}


class Attributor:
    name = "N8_attributor"

    def run(self, state: RunState, failed: list[CheckResult]) -> list[FaultAttribution]:
        by_rule: dict[str, list[CheckResult]] = {}
        for check in failed:
            if not check.hard or check.passed:
                continue
            by_rule.setdefault(check.rule_id, []).append(check)

        attributions: list[FaultAttribution] = []
        for rule_id, checks in by_rule.items():
            rule = state.rules.get(rule_id)
            conflict = self._touching_conflict(state, rule_id, [c for c in failed if not c.passed])
            if conflict is not None and not any(c.validator == "policy" for c in checks):
                attributions.append(FaultAttribution(
                    attribution_id=new_id("attr"), check_ids=[c.check_id for c in checks],
                    root_cause=RootCause.RULE_CONFLICT, decided_by="deterministic",
                    rule_ids=[conflict.rule_a, conflict.rule_b],
                    source_span=self._span(rule),
                    reasoning=f"失败轨迹同时命中冲突两端：{conflict.reason}",
                    suggested_guard=None,
                ))
                continue

            soft_rule = rule is not None and rule.spec is None
            for check in checks:
                if soft_rule:
                    attributions.append(FaultAttribution(
                        attribution_id=new_id("attr"), check_ids=[check.check_id],
                        root_cause=RootCause.PROMPT_AMBIGUITY, decided_by="llm",
                        rule_ids=[rule_id], source_span=self._span(rule),
                        confidence=0.6,
                        reasoning="规则无 spec，只能由判官判定语义歧义，置信度下调",
                    ))
                    continue
                root = _VALIDATOR_TO_ROOT.get(check.validator, RootCause.PROMPT_AMBIGUITY)
                attributions.append(FaultAttribution(
                    attribution_id=new_id("attr"), check_ids=[check.check_id],
                    root_cause=root, decided_by="deterministic",
                    rule_ids=[rule_id], source_span=self._span(rule),
                    confidence=1.0,
                    reasoning=(f"校验器 {check.validator} 判定失败，证据："
                               f"{self._short(check.evidence)}；规则已有可执行 spec，"
                               "说明缺的是外层确定性护栏而非语义本身"),
                    suggested_guard=_VALIDATOR_TO_GUARD.get(check.validator),
                ))
        return attributions

    def _touching_conflict(self, state: RunState, rule_id: str,
                           failed: list[CheckResult]) -> ConflictEdge | None:
        failed_rules = {c.rule_id for c in failed}
        for edge in state.conflicts.values():
            pair = {edge.rule_a, edge.rule_b}
            if rule_id in pair and pair <= failed_rules:
                return edge
        return None

    @staticmethod
    def _span(rule: Rule | None) -> SourceSpan | None:
        if rule and rule.source_spans:
            return rule.source_spans[0]
        return None

    @staticmethod
    def _short(evidence: dict) -> str:
        keys = ("expected", "actual", "diff", "violations", "errors", "hit_actions")
        return ", ".join(f"{k}={evidence[k]}" for k in keys if k in evidence and evidence[k])
