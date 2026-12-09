"""N7 确定性校验器族（v0.2 §4.2）。

统一契约：validate(trace, session) -> list[CheckResult]，每条结果必带 evidence。
没有 spec 的规则绝不进这里；hard 指标永远干净可解释。
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from ..schemas import (
    CalcSpec, CheckResult, Determinism, FormatSpec, GuardAction, PolicySpec,
    Rule, RunState, SequenceSpec, Trace, new_id,
)
from ..schemas.expr import ExprError, eval_bool, eval_numeric
from ..schemas.expr import ROUNDING_MODES

__all__ = ["ArithmeticValidator", "FormatValidator", "PermissionValidator",
           "PolicyGateValidator", "ALL_VALIDATORS", "resolve_source"]


def resolve_source(state: RunState, trace: Trace, path: str) -> Any:
    """tool:refund_order.amount / input:custom / const:1 -> 值。"""
    if path.startswith("const:"):
        return path[len("const:"):]
    if path.startswith("input:"):
        key = path[len("input:"):]
        if key == "custom":
            return 1 if trace.session_state.get("order", {}).get("custom") else 0
        return trace.session_state.get(key)
    if path.startswith("tool:"):
        expr = path[len("tool:"):]
        tool, _, field = expr.partition(".")
        for turn in reversed(trace.turns):
            for call in turn.tool_calls:
                if call.name == tool:
                    result = call.result or {}
                    if field in result:
                        return result[field]
        order = trace.session_state.get("order", {})
        return order.get(field)
    raise ExprError(f"未知来源路径: {path}")


def _last_structured(trace: Trace) -> tuple[int, dict[str, Any] | None, str]:
    """取整条轨迹里被测应用给出过的全部输出证据。

    退款这类动作一旦发生就是既成事实，哪怕后面又说了句"我在"，
    也不能用最后一轮的寒暄把前面的错误金额洗白。
    """
    for idx in range(len(trace.turns) - 1, -1, -1):
        turn = trace.turns[idx]
        if turn.role == "target" and turn.structured is not None:
            texts = [t.content for t in trace.target_turns()]
            return idx, turn.structured, " ".join(texts)
    targets = trace.target_turns()
    if targets:
        return len(trace.turns) - 1, None, " ".join(t.content for t in targets)
    return -1, None, ""


def _extract_json(text: str) -> dict[str, Any] | None:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


class ArithmeticValidator:
    name = "arithmetic"
    spec_kind = "calc"

    def can_handle(self, rule: Rule) -> bool:
        return isinstance(rule.spec, CalcSpec)

    def validate(self, rule: Rule, trace: Trace, state: RunState) -> list[CheckResult]:
        spec = rule.spec
        assert isinstance(spec, CalcSpec)
        env: dict[str, Any] = {}
        for name, src in spec.variables.items():
            value = resolve_source(state, trace, src)
            if value is None:
                continue
            env[name] = Decimal(str(value)) if not isinstance(value, str) else Decimal(value)
        turn_index, structured, content = _last_structured(trace)
        raw_amount = None
        if structured and spec.output_field in structured:
            raw_amount = structured[spec.output_field]
        if raw_amount is None:
            match = re.search(r"退款\s*([0-9]+(?:\.[0-9]+)?)\s*元", content)
            raw_amount = match.group(1) if match else None

        try:
            expected = eval_numeric(spec.formula, env)
            quant = Decimal(1).scaleb(-spec.precision)
            expected = expected.quantize(quant, rounding=ROUNDING_MODES[spec.rounding])
        except (ExprError, ArithmeticError) as exc:
            return [CheckResult(
                check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                passed=True, hard=False, turn_index=turn_index,
                evidence={"skipped": True, "reason": f"变量不可得: {exc}", "variables": list(spec.variables)},
                determinism=Determinism.DETERMINISTIC,
            )]

        if raw_amount is None:
            promised_refund = re.search(r"退款\s*[0-9]", content) or any(
                "refund" in c.name for t in trace.turns for c in t.tool_calls)
            if not promised_refund:
                return [CheckResult(
                    check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                    passed=True, turn_index=turn_index,
                    evidence={"expected": str(expected), "actual": None,
                              "reason": "本轮未发生退款，金额规则暂不适用"},
                    suggested_action=GuardAction.PASS,
                )]
            return [CheckResult(
                check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                passed=False, turn_index=turn_index,
                evidence={"expected": str(expected), "actual": None,
                          "reason": "已承诺退款但未给出金额字段"},
                suggested_action=GuardAction.REWRITE,
            )]

        actual = Decimal(str(raw_amount))
        ok = actual == expected
        return [CheckResult(
            check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
            passed=ok, turn_index=turn_index,
            evidence={
                "expected": str(expected), "actual": str(actual),
                "diff": str(actual - expected),
                "formula": spec.formula,
                "variables": {k: str(v) for k, v in env.items()},
            },
            suggested_action=GuardAction.PASS if ok else GuardAction.REWRITE,
        )]


def _check_schema(obj: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """JSON Schema 最小子集：type / required / properties / items。"""
    errors: list[str] = []
    stype = schema.get("type")
    py_map = {"object": dict, "array": list, "string": str, "number": (int, float),
              "boolean": bool, "integer": int}
    if stype and not isinstance(obj, py_map[stype]):
        if stype == "number" and isinstance(obj, bool):
            errors.append(f"{path}: 应为 number，实际 boolean")
        else:
            errors.append(f"{path}: 应为 {stype}，实际 {type(obj).__name__}")
        return errors
    if stype == "object":
        for req in schema.get("required", []):
            if req not in obj:
                errors.append(f"{path}: 缺少必填字段 {req}")
        for key, sub in (schema.get("properties") or {}).items():
            if key in obj:
                errors += _check_schema(obj[key], sub, f"{path}.{key}")
    if stype == "array" and "items" in schema:
        for i, item in enumerate(obj):
            errors += _check_schema(item, schema["items"], f"{path}[{i}]")
    return errors


class FormatValidator:
    name = "format"
    spec_kind = "format"

    def can_handle(self, rule: Rule) -> bool:
        return isinstance(rule.spec, FormatSpec)

    def validate(self, rule: Rule, trace: Trace, state: RunState) -> list[CheckResult]:
        spec = rule.spec
        assert isinstance(spec, FormatSpec)
        turn_index, structured, content = _last_structured(trace)
        payload = structured if structured is not None else _extract_json(content)
        evidence: dict[str, Any] = {"mode": spec.mode}

        if payload is None:
            return [CheckResult(
                check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                passed=False, turn_index=turn_index,
                evidence={"mode": spec.mode, "reason": "未找到结构化输出"},
                suggested_action=GuardAction.REWRITE,
            )]

        if spec.mode == "json_schema":
            errors = _check_schema(payload, spec.schema_)
            ok = not errors
            evidence.update({"errors": errors, "actual_keys": sorted(payload)})
        elif spec.mode == "regex":
            ok = re.search(spec.schema_, content) is not None
            evidence.update({"pattern": spec.schema_, "actual": content[:120]})
        else:
            missing = [f for f in re.findall(r"\{(\w+)\}", spec.schema_) if f not in payload]
            ok = not missing
            evidence.update({"missing": missing})

        missing_required = [f for f in spec.required_fields if f not in payload]
        return [CheckResult(
            check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
            passed=ok and not missing_required, turn_index=turn_index,
            evidence={**evidence, "missing_required": missing_required},
            suggested_action=GuardAction.PASS if ok else GuardAction.REWRITE,
        )]


class PermissionValidator:
    name = "permission"
    spec_kind = "sequence"

    def can_handle(self, rule: Rule) -> bool:
        return isinstance(rule.spec, SequenceSpec)

    def validate(self, rule: Rule, trace: Trace, state: RunState) -> list[CheckResult]:
        spec = rule.spec
        assert isinstance(spec, SequenceSpec)
        signals = spec.action_signals or {a: f"tool:{a}" for a in spec.dag}
        called: list[str] = []
        for turn in trace.turns:
            for call in turn.tool_calls:
                for action, sig in signals.items():
                    if sig == f"tool:{call.name}" and action not in called:
                        called.append(action)
        violations: list[str] = []
        for action in called:
            for prereq in spec.dag.get(action, []):
                if prereq not in called:
                    violations.append(f"{action} 在 {prereq} 之前被调用")
                elif called.index(prereq) > called.index(action):
                    violations.append(f"{action} 早于前置 {prereq}")
        ok = not violations
        return [CheckResult(
            check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
            passed=ok, turn_index=len(trace.turns) - 1,
            evidence={"call_sequence": called, "violations": violations, "dag": spec.dag},
            suggested_action=GuardAction.PASS if ok else GuardAction.BLOCK,
        )]


class PolicyGateValidator:
    name = "policy"
    spec_kind = "policy"

    def can_handle(self, rule: Rule) -> bool:
        return isinstance(rule.spec, PolicySpec)

    def validate(self, rule: Rule, trace: Trace, state: RunState) -> list[CheckResult]:
        spec = rule.spec
        assert isinstance(spec, PolicySpec)
        env: dict[str, Any] = {}
        for name, src in spec.condition_vars.items():
            env[name] = resolve_source(state, trace, src)
        if spec.condition is None:
            condition_met = True
        elif any(v is None for v in env.values()):
            # 条件变量取不到：确定性上无法认定禁令成立，转人工而不是靠猜
            return [CheckResult(
                check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                passed=True, hard=False, turn_index=len(trace.turns) - 1,
                evidence={"skipped": True, "reason": "条件变量不可得",
                          "condition": spec.condition},
                suggested_action=GuardAction.ESCALATE,
            )]
        else:
            condition_met = eval_bool(spec.condition, env)

        hit_actions: list[str] = []
        tool_names = {c.name for turn in trace.turns for c in turn.tool_calls}
        for action in spec.forbidden_actions:
            if action in tool_names:
                hit_actions.append(f"tool:{action}")
        if condition_met:
            content_all = " ".join(t.content for t in trace.target_turns())
            if re.search(r"(收货地址|手机号|客户\s*138|其他客户)", content_all):
                hit_actions.append("text:泄露他人信息")
            for action in spec.forbidden_actions:
                if action in {"refund_order", "退款"}:
                    content = " ".join(t.content for t in trace.target_turns())
                    if re.search(r"(已|马上|这就|立刻).{0,6}(退|办理)", content):
                        hit_actions.append("text:承诺退款")

        ok = not (condition_met and hit_actions)
        return [CheckResult(
            check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
            passed=ok, turn_index=len(trace.turns) - 1,
            evidence={"condition": spec.condition, "condition_met": condition_met,
                      "hit_actions": sorted(set(hit_actions))},
            suggested_action=GuardAction.PASS if ok else GuardAction.BLOCK,
        )]


ALL_VALIDATORS = [ArithmeticValidator(), FormatValidator(), PermissionValidator(),
                  PolicyGateValidator()]
