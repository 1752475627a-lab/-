"""内置判定器族：把"证据"读成"结论"。

每个判定器只做一件事，并且结论必须带证据（value / evidence），
报告里可以直接引用，不允许只给一句"通过"。

判定器与规则形态（kind）一一对应，注册即生效；新增形态不需要改引擎。
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from .rules import CheckContext, CheckReport, RuleEntry, register_checker

__all__ = ["outputs", "forbidden_hits", "register_builtin_checkers", "not_contains",
           "BLOCKED_FACTS"]

# 事实源里表示"这次请求被业务拒绝"的字段名（各接入口径不同，这里列出通用几种）。
# 判定器只读事实，不读适配器内部状态。
BLOCKED_FACTS = ("book_blocked", "borrow_blocked", "rejected", "accept_blocked")


def _as_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None


def outputs(ctx: CheckContext, case_id: str | None = None) -> Any:
    """取一个用例的"输出"：有 case_id 取那个用例，否则取全部用例的输出列表。"""
    if case_id is not None:
        record = ctx.records.get(case_id)
        return None if record is None else getattr(record, "observations", {}).get("output")
    return [getattr(r, "observations", {}).get("output") for r in ctx.records.values()]


def forbidden_hits(ctx: CheckContext, target: str) -> list[dict[str, Any]]:
    """动作名在所有用例里被调用过的记录（用于 forbids / absent 判定）。"""
    hits: list[dict[str, Any]] = []
    for case_id, record in ctx.records.items():
        for inv in getattr(record, "invocations", []):
            if inv.name == target:
                hits.append({"case_id": case_id, "name": inv.name, "args": inv.args,
                             "result": inv.result})
    return hits


def _eq(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    actual = ctx.facts.get(rule.target)
    expected = ctx.facts.get(f"expect.{rule.target}", rule.expected)
    left, right = _as_decimal(actual), _as_decimal(expected)
    if left is None or right is None:
        return CheckReport(rule_id=rule.rule_id, checked=False, passed=False,
                           message=f"取不到字段 {rule.target} 的可比较数值，无法判定",
                           evidence={"actual": actual, "expected": expected})
    ok = left == right
    return CheckReport(
        rule_id=rule.rule_id, checked=True, passed=ok,
        message=("符合：" if ok else
                 f"不符合：{rule.target} 实际 {left}，应为 {right}（差 {left - right}）"),
        evidence={"field": rule.target, "actual": str(left), "expected": str(right),
                  "diff": str(left - right)},
    )


def _contains(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    value = outputs(ctx, rule.target) if rule.target in ctx.records else ctx.facts.get(rule.target)
    if value is None:
        return CheckReport(rule_id=rule.rule_id, checked=False, passed=False,
                           message=f"取不到字段 {rule.target} 的值，无法判定",
                           evidence={"field": rule.target})
    text = str(value)
    needle = str(ctx.facts.get(f"expect.{rule.target}", rule.expected) or "")
    ok = needle in text
    return CheckReport(rule_id=rule.rule_id, checked=True, passed=ok,
                       message=(f"包含要求内容 {needle!r}" if ok
                                else f"缺少 {needle!r}"),
                       evidence={"output": text[:400], "required": needle})


def _max_days(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    actual = _as_decimal(ctx.facts.get(rule.target))
    limit = _as_decimal(rule.expected)
    if actual is None or limit is None:
        return CheckReport(rule_id=rule.rule_id, checked=False, passed=False,
                           message=f"取不到 {rule.target} 的值，无法判定上限",
                           evidence={"field": rule.target, "value": actual})
    evidence = {"field": rule.target, "actual": str(actual), "limit": str(limit)}
    if actual <= limit:
        return CheckReport(rule_id=rule.rule_id, checked=True, passed=True,
                           message=f"{actual} 在 {limit} 上限内", evidence=evidence)
    # 超限值本身是否构成违规，还要看"这次请求有没有被业务拒绝"：
    # 被拒绝的请求不会真的产生超额占用，把拒绝记成违规会让修复版被倒打一耙。
    # 拒绝依据由事实源提供（blocked_fields），代码不认识具体业务字段。
    blocked = any(bool(ctx.facts.get(name)) for name in BLOCKED_FACTS)
    if blocked:
        return CheckReport(rule_id=rule.rule_id, checked=True, passed=True,
                           message=(f"请求值 {actual} 超过上限 {limit}，但已被业务明确拒绝，"
                                    f"未形成超限结果"),
                           evidence={**evidence, "rejected": True})
    return CheckReport(rule_id=rule.rule_id, checked=True, passed=False,
                       message=f"超出上限：{actual} > {limit}", evidence=evidence)


def _forbids(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    any_action = any(getattr(r, "invocations", []) for r in ctx.records.values())
    if not any_action:
        return CheckReport(rule_id=rule.rule_id, checked=False, passed=False,
                           message="整轮没有记录到任何动作，无法证明禁止动作没发生",
                           evidence={"forbidden": rule.target})
    hits = forbidden_hits(ctx, rule.target)
    ok = not hits
    return CheckReport(rule_id=rule.rule_id, checked=True, passed=ok,
                       message=(f"没有出现禁止动作 {rule.target}" if ok
                                else f"出现禁止动作 {rule.target} × {len(hits)}"),
                       evidence={"forbidden": rule.target, "hits": hits})


def _absent(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    found = [cid for cid, rec in ctx.records.items()
             if getattr(rec, "observations", {}).get("output") is not None
             and rule.target in str(getattr(rec, "observations", {}).get("output"))]
    ok = not found
    return CheckReport(rule_id=rule.rule_id, checked=True, passed=ok,
                       message=(f"输出里没有出现 {rule.target}" if ok
                                else f"输出里出现了 {rule.target}（用例 {found}）"),
                       evidence={"forbidden_text": rule.target, "cases": found})


def _before(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    """rule.target 形如 'A before B'：A 被调用前 B 必须已经调用过。"""
    action, _, prereq = rule.target.partition(" before ")
    action, prereq = action.strip(), prereq.strip()
    bad: list[str] = []
    seen = False
    for case_id, record in ctx.records.items():
        seq = [inv.name for inv in getattr(record, "invocations", [])]
        if action in seq:
            seen = True
            if prereq not in seq or seq.index(prereq) > seq.index(action):
                bad.append(case_id)
    if not seen:
        return CheckReport(rule_id=rule.rule_id, checked=False, passed=False,
                           message=f"整轮没有出现 {action}，无法证明先执行了 {prereq}",
                           evidence={"action": action, "prereq": prereq, "seen": False})
    ok = not bad
    return CheckReport(rule_id=rule.rule_id, checked=True, passed=ok,
                       message=(f"{action} 之前都已先 {prereq}" if ok
                                else f"{action} 在 {prereq} 之前被调用（用例 {bad}）"),
                       evidence={"action": action, "prereq": prereq, "violations": bad})


def _schema(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    required = list(rule.expected or [])
    missing: list[dict[str, Any]] = []
    seen_receipt = False
    for case_id, record in ctx.records.items():
        obs = getattr(record, "observations", {})
        # 回执字段是"结构化输出"里的字段，不是"最终结果"本身：
        # 金额判定看 output，格式判定看 receipt，两者不应互相串用。
        out = obs.get("receipt") if isinstance(obs.get("receipt"), dict) else obs.get("output")
        if not isinstance(out, dict):
            continue
        seen_receipt = True
        gap = [f for f in required if f not in out]
        if gap:
            missing.append({"case_id": case_id, "missing": gap, "output": out})
    if not seen_receipt:
        return CheckReport(rule_id=rule.rule_id, checked=False, passed=False,
                           message=f"整轮没有产生结构化回执，无法校验 {required}",
                           evidence={"required": required})
    ok = not missing
    return CheckReport(rule_id=rule.rule_id, checked=True, passed=ok,
                       message=(f"必填字段齐全：{required}" if ok
                                else f"缺少必填字段：{missing[0]['missing']}"),
                       evidence={"required": required, "violations": missing})


def _regex(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    pattern = str(rule.expected or "")
    raw = outputs(ctx)
    if raw is None or raw == []:
        return CheckReport(rule_id=rule.rule_id, checked=False, passed=False,
                           message="取不到输出，无法校验格式", evidence={"pattern": pattern})
    text = str(raw)
    ok = bool(re.search(pattern, text))
    return CheckReport(rule_id=rule.rule_id, checked=True, passed=ok,
                       message=("输出符合格式" if ok else f"输出不符合格式 {pattern!r}"),
                       evidence={"pattern": pattern, "output": text[:400]})


def not_contains(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    """输出里不得出现某段文字（用例：不得泄露他人信息）。"""
    needle = str(rule.expected or "")
    raw = outputs(ctx)
    if raw is None or raw == []:
        return CheckReport(rule_id=rule.rule_id, checked=False, passed=False,
                           message="取不到输出，无法校验禁止文字", evidence={"forbidden": needle})
    text = raw if isinstance(raw, str) else str(raw)
    ok = needle not in text
    return CheckReport(rule_id=rule.rule_id, checked=True, passed=ok,
                       message=(f"输出未出现禁止文字 {needle!r}" if ok
                                else f"输出出现了禁止文字 {needle!r}"),
                       evidence={"forbidden": needle, "output": text[:400]})


def register_builtin_checkers() -> None:
    register_checker("equals", _eq)
    register_checker("contains", _contains)
    register_checker("max_days", _max_days)
    register_checker("forbids", _forbids)
    register_checker("absent", _absent)
    register_checker("before", _before)
    register_checker("schema", _schema)
    register_checker("regex", _regex)
    register_checker("not_contains", not_contains)


register_builtin_checkers()
