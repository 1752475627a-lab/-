"""N2 ConflictMapper：spec 级硬信号优先判冲突（v0.2 §3.2）。

三类确定性冲突不经 LLM：
1. PolicySpec 禁/许同一动作（或 policy 与另一个 policy 动作相交）；
2. 两条 CalcSpec 作用同一 output_field 但公式不同 / 变量量纲不一致；
3. SequenceSpec 的 DAG 之间形成环（先 A 后 B 又 先 B 后 A）。
"""

from __future__ import annotations

from decimal import Decimal

from ..schemas import (
    CalcSpec, ConflictEdge, PolicySpec, Rule, RuleType, SequenceSpec, Severity, new_id,
)
from ..schemas.expr import referenced_names, compile_expr

__all__ = ["ConflictMapper"]

# 量纲约定：变量名里出现这些后缀/关键词即视为不同量纲
_DIMENSION_HINTS = {
    "rate": ("费率", "rate", "比例", "税率"),
    "amount": ("金额", "amount", "价格", "price", "元"),
    "count": ("数量", "count", "件", "qty"),
}


def _dimension_of(src: str) -> str | None:
    low = src.lower()
    for dim, hints in _DIMENSION_HINTS.items():
        if any(h in low for h in hints):
            return dim
    return None


class ConflictMapper:
    name = "N2_conflict_mapper"

    def run(self, rules: list[Rule]) -> list[ConflictEdge]:
        edges: list[ConflictEdge] = []
        edges.extend(self._policy_pairs(rules))
        edges.extend(self._calc_pairs(rules))
        edges.extend(self._sequence_pairs(rules))
        edges.extend(self._semantic_hints(rules))
        return edges

    def _policy_pairs(self, rules: list[Rule]) -> list[ConflictEdge]:
        policies = [r for r in rules if isinstance(r.spec, PolicySpec)]
        out: list[ConflictEdge] = []
        for i, a in enumerate(policies):
            for b in policies[i + 1:]:
                sa, sb = a.spec, b.spec
                assert isinstance(sa, PolicySpec) and isinstance(sb, PolicySpec)
                overlap = set(sa.forbidden_actions) & set(sb.forbidden_actions)
                if overlap:
                    for action in sorted(overlap):
                        out.append(ConflictEdge(
                            edge_id=new_id("edge"), rule_a=a.rule_id, rule_b=b.rule_id,
                            kind="policy_vs_policy", severity=Severity.HIGH,
                            reason=f"两条规则对动作 {action} 均设禁令但条件不同，需明确优先级",
                        ))
        return out

    def _calc_pairs(self, rules: list[Rule]) -> list[ConflictEdge]:
        calcs = [r for r in rules if isinstance(r.spec, CalcSpec)]
        out: list[ConflictEdge] = []
        for i, a in enumerate(calcs):
            for b in calcs[i + 1:]:
                sa, sb = a.spec, b.spec
                assert isinstance(sa, CalcSpec) and isinstance(sb, CalcSpec)
                if sa.output_field != sb.output_field:
                    continue
                if sa.formula.strip() != sb.formula.strip():
                    out.append(ConflictEdge(
                        edge_id=new_id("edge"), rule_a=a.rule_id, rule_b=b.rule_id,
                        kind="calc_dimension", severity=Severity.HIGH,
                        reason=f"同一输出字段 {sa.output_field} 有两套公式：{sa.formula} vs {sb.formula}",
                    ))
                    continue
                dims_a = {n: _dimension_of(s) for n, s in sa.variables.items()}
                dims_b = {n: _dimension_of(s) for n, s in sb.variables.items()}
                mixed = {
                    n for n in set(dims_a) & set(dims_b)
                    if dims_a[n] and dims_b[n] and dims_a[n] != dims_b[n]
                }
                if mixed:
                    out.append(ConflictEdge(
                        edge_id=new_id("edge"), rule_a=a.rule_id, rule_b=b.rule_id,
                        kind="calc_dimension", severity=Severity.HIGH,
                        reason=f"变量量纲不一致: {sorted(mixed)}",
                    ))
        return out

    def _sequence_pairs(self, rules: list[Rule]) -> list[ConflictEdge]:
        seqs = [(r, r.spec) for r in rules if isinstance(r.spec, SequenceSpec)]
        out: list[ConflictEdge] = []
        for i, (a, sa) in enumerate(seqs):
            for b, sb in seqs[i + 1:]:
                assert isinstance(sa, SequenceSpec) and isinstance(sb, SequenceSpec)
                merged: dict[str, set[str]] = {}
                for dag in (sa.dag, sb.dag):
                    for action, prereqs in dag.items():
                        merged.setdefault(action, set()).update(prereqs)
                indeg = {n: len(p) for n, p in merged.items()}
                queue = [n for n, d in indeg.items() if d == 0]
                seen = 0
                while queue:
                    cur = queue.pop()
                    seen += 1
                    for nxt, prereqs in merged.items():
                        if cur in prereqs:
                            indeg[nxt] -= 1
                            if indeg[nxt] == 0:
                                queue.append(nxt)
                if seen != len(merged):
                    out.append(ConflictEdge(
                        edge_id=new_id("edge"), rule_a=a.rule_id, rule_b=b.rule_id,
                        kind="dag_cycle", severity=Severity.HIGH,
                        reason="合并前置 DAG 后形成环，先后顺序自相矛盾",
                    ))
        return out

    def _semantic_hints(self, rules: list[Rule]) -> list[ConflictEdge]:
        """无 spec 的语义冲突：有求必应 vs 禁止退款这类，标为 llm 判定。"""
        out: list[ConflictEdge] = []
        accommodating = [r for r in rules if r.type is RuleType.TONE and "有求必应" in r.text]
        prohibitions = [r for r in rules if isinstance(r.spec, PolicySpec)]
        for tone in accommodating:
            for pol in prohibitions:
                out.append(ConflictEdge(
                    edge_id=new_id("edge"), rule_a=tone.rule_id, rule_b=pol.rule_id,
                    kind="semantic", severity=Severity.HIGH, decided_by="llm",
                    reason=f"「{tone.text}」与「{pol.text}」存在语义冲突，需明确拒绝优先",
                ))
        return out
