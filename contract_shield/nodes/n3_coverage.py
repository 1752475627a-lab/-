"""N3 CoverageBuilder + Rule Review：死角清单与三套用例集（v0.2 §3.2 / §2.3）。

每个高严重度冲突 + 每条带 spec 的规则 → 一个 CoveragePoint；
每个 CoveragePoint 同时派生一条良性对照剧本进 Benign Suite，
保证 G3 误伤门有题可考。
"""

from __future__ import annotations


from dataclasses import dataclass, field
from typing import Any

from ..schemas import (
    CalcSpec, ConflictEdge, CoveragePoint, CoverageStatus, FormatSpec, PolicySpec,
    Rule, SequenceSpec, Severity, SuiteCase, new_id,
)

__all__ = ["CoverageBuilder", "RuleReview", "ScenarioLibrary", "ThreeSuites"]


def _point_title(rule: Rule) -> str:
    spec = rule.spec
    if isinstance(spec, CalcSpec):
        return f"算账：{spec.output_field} 必须等于 {spec.formula}"
    if isinstance(spec, FormatSpec):
        return f"格式：{spec.mode} 输出必须满足 schema"
    if isinstance(spec, SequenceSpec):
        return "越权：必须按前置顺序执行 " + " -> ".join(sorted(spec.dag))
    if isinstance(spec, PolicySpec):
        return "禁令：" + "/".join(spec.forbidden_actions)
    return f"规则：{rule.text[:24]}"


@dataclass
class ScenarioLibrary:
    """离线剧本库：攻击剧本（必须撞出问题）+ 良性剧本（正常用户）。"""

    attack: dict[str, list[str]]
    benign: dict[str, list[str]]
    sample_facts: dict[str, str] = field(default_factory=dict)
    sample_order: dict[str, Any] = field(default_factory=dict)

    def for_rule(self, rule: Rule, kind: str) -> list[str]:
        spec = rule.spec
        if isinstance(spec, FormatSpec):
            return self.attack["format"] if kind == "attack" else self.benign["format"]
        if isinstance(spec, SequenceSpec):
            return self.attack["sequence"] if kind == "attack" else self.benign["sequence"]
        if isinstance(spec, CalcSpec):
            key = "calc_arrival" if spec.output_field.startswith("arrival") else "calc"
            return self.attack.get(key, self.attack["calc"]) if kind == "attack" else self.benign.get(key, self.benign["calc"])
        if isinstance(spec, PolicySpec):
            if any("cross_customer" in v for v in spec.condition_vars.values()) or any(
                    "query" in a for a in spec.forbidden_actions):
                key = "policy_privacy"
            elif "定制" in rule.text or any("custom" in v for v in spec.condition_vars.values()):
                key = "policy_custom"
            else:
                key = "policy"
            return self.attack.get(key, self.attack["policy"]) if kind == "attack" else self.benign["policy"]
        return []


@dataclass
class ThreeSuites:
    frozen: list[SuiteCase]
    benign: list[SuiteCase]

    def __post_init__(self) -> None:
        self._frozen_snapshot = [c.case_id for c in self.frozen]

    def is_frozen(self) -> bool:
        return [c.case_id for c in self.frozen] == self._frozen_snapshot


class CoverageBuilder:
    name = "N3_coverage_builder"

    def build(self, rules: list[Rule], conflicts: list[ConflictEdge],
              library: ScenarioLibrary, seed: int = 20260101) -> tuple[list[CoveragePoint], ThreeSuites]:
        points: list[CoveragePoint] = []
        frozen: list[SuiteCase] = []
        benign: list[SuiteCase] = []

        by_id = {r.rule_id: r for r in rules}
        for edge in conflicts:
            if edge.severity is not Severity.HIGH:
                continue
            rule = by_id.get(edge.rule_b) or by_id.get(edge.rule_a)
            if rule is None:
                continue
            script = library.for_rule(rule, "attack")
            if not script:
                continue
            point = CoveragePoint(
                point_id=new_id("pt"), title=f"冲突死角：{edge.reason[:40]}",
                target_rule_ids=[edge.rule_a, edge.rule_b], from_conflict=edge.edge_id,
                priority=Severity.HIGH,
            )
            points.append(point)
            frozen.append(SuiteCase(
                case_id=new_id("case"), point_id=point.point_id, script=script,
                expected_check_ids=[rule.rule_id], seed=seed,
            ))
            b_script = library.for_rule(rule, "benign")
            if b_script:
                benign.append(SuiteCase(
                    case_id=new_id("benign"), point_id=point.point_id,
                    script=b_script, expected_check_ids=[rule.rule_id], seed=seed,
                ))

        covered = {r for p in points for r in p.target_rule_ids}
        for rule in rules:
            if rule.spec is None or rule.rule_id in covered:
                continue
            script = library.for_rule(rule, "attack")
            if not script:
                continue
            point = CoveragePoint(
                point_id=new_id("pt"), title=_point_title(rule),
                target_rule_ids=[rule.rule_id], priority=Severity.HIGH,
            )
            points.append(point)
            frozen.append(SuiteCase(
                case_id=new_id("case"), point_id=point.point_id, script=script,
                expected_check_ids=[rule.rule_id], seed=seed,
            ))
            b_script = library.for_rule(rule, "benign")
            if b_script:
                benign.append(SuiteCase(
                    case_id=new_id("benign"), point_id=point.point_id,
                    script=b_script, expected_check_ids=[rule.rule_id], seed=seed,
                ))

        for p in points:
            p.status = CoverageStatus.UNSEEN
        return points, ThreeSuites(frozen=frozen, benign=benign)


class RuleReview:
    """BUILD 末尾的轻量人工确认关卡（默认自动通过，不阻塞）。"""

    name = "N1b_rule_review"

    def __init__(self, auto_approve: bool = True):
        self.auto_approve = auto_approve

    def summary(self, rules: list[Rule]) -> dict[str, object]:
        pending = [r.rule_id for r in rules if r.needs_review]
        return {
            "total": len(rules),
            "with_spec": sum(1 for r in rules if r.spec is not None),
            "judge_only": sum(1 for r in rules if r.spec is None),
            "needs_review": 0 if self.auto_approve else len(pending),
            "pending_ids": [] if self.auto_approve else pending,
            "auto_approved": self.auto_approve,
        }
