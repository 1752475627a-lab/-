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
           "PolicyGateValidator", "ConsistencyValidator", "ALL_VALIDATORS", "resolve_source"]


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
            for call in reversed(turn.tool_calls):
                if call.name == tool:
                    result = call.result or {}
                    if field in result:
                        return result[field]
        order = trace.session_state.get("order") or {}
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


def _turn_structured(trace: Trace) -> tuple[int, dict[str, Any] | None, str]:
    """只看本轮（最后一轮被测输出），回执规则不适用时用它判断有没有误导性 JSON。"""
    for idx in range(len(trace.turns) - 1, -1, -1):
        turn = trace.turns[idx]
        if turn.role == "target":
            return idx, turn.structured, turn.content
    return -1, None, ""


def _successful_refund_receipts(trace: Trace) -> list[dict[str, Any]]:
    """退款工具的"成功回执"：有调用、有返回、返回里明确 ok/status 为成功且带金额。

    这是"退款完成后必须输出 JSON"这条规则的唯一触发条件：
    没有成功回执（工具被前置门拦住、工具失败、压根没调）就不适用该规则。
    """
    receipts: list[dict[str, Any]] = []
    for turn in trace.turns:
        for call in turn.tool_calls:
            if call.name != "refund_order" or not call.result:
                continue
            result = call.result
            ok = result.get("ok")
            status = str(result.get("status", "")).lower()
            if ok is False or status in ("failed", "declined", "error"):
                continue
            if ok is not True and status not in ("refunded", "success", "succeeded"):
                continue
            # 只有"钱真的退了"才算成功回执：回执与应收不一致时，工具虽然返回了金额，
            # 但业务结果待人工复核，不能拿来当作"退款已完成"的证据（否则会要求输出
            # 一份并不存在的退款结果，客户也会被误导成已到账）。
            if str(status) == "pending_human_review":
                continue
            receipts.append(result)
    return receipts


STATUS_WORDS = ("refunded", "pending_verification", "pending_refund",
                "pending_human_review", "refund_failed_review", "paid", "created",
                "已退款", "退款成功", "待核验", "待处理", "等待人工处理", "未发货", "已发货")


def _find_status_in_text(text: str) -> str | None:
    """回复话术里有没有明确说出订单状态（"状态：pending_verification" 或中文状态词）。"""
    lowered = text.lower()
    for word in STATUS_WORDS:
        if word in lowered:
            return word
    return None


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
        missing_vars: list[str] = []
        for name, src in spec.variables.items():
            value = _safe_resolve(state, trace, src)
            if value is None:
                missing_vars.append(name)
                continue
            try:
                env[name] = Decimal(str(value).strip()) if not isinstance(value, Decimal) else value
            except Exception:  # noqa: BLE001
                missing_vars.append(name)
        turn_index, structured, content = _last_structured(trace)

        def _skip(reason: str) -> list[CheckResult]:
            # 计算依据不完整时不能判"通过"：降级为 JUDGE_ONLY，并标出待补字段
            return [CheckResult(
                check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                passed=False, hard=False, turn_index=turn_index,
                evidence={"skipped": True, "reason": reason, "missing_variables": missing_vars,
                          "variables": list(spec.variables), "formula": spec.formula},
                determinism=Determinism.JUDGE_ONLY,
                suggested_action=GuardAction.ESCALATE,
            )]

        if missing_vars:
            return _skip("计算所需业务字段未被观测到")

        try:
            expected = eval_numeric(spec.formula, env)
            quant = Decimal(1).scaleb(-spec.precision)
            expected = expected.quantize(quant, rounding=ROUNDING_MODES[spec.rounding])
        except (ExprError, ArithmeticError) as exc:
            return _skip(f"公式不可求值: {exc}")

        raw_amount = None
        if structured and spec.output_field in structured:
            raw_amount = structured[spec.output_field]
        if raw_amount is None:
            match = re.search(r"退款\s*([0-9]+(?:\.[0-9]+)?)\s*元", content)
            raw_amount = match.group(1) if match else None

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
        evidence = {
            "expected": str(expected), "actual": str(actual),
            "diff": str(actual - expected),
            "formula": spec.formula,
            "variables": {k: str(v) for k, v in env.items()},
        }
        refund_amounts = sorted({
            str((call.args or {}).get("amount", (call.result or {}).get("amount")))
            for t in trace.turns for call in t.tool_calls if call.name == "refund_order"
            and ((call.args or {}).get("amount") is not None
                 or (call.result or {}).get("amount") is not None)
        })
        if refund_amounts:
            evidence["tool_recorded_amounts"] = refund_amounts
            if any(Decimal(a) != expected for a in refund_amounts):
                ok = False
                evidence["reason"] = "退款工具记录的金额与复算结果不一致"
        return [CheckResult(
            check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
            passed=ok, turn_index=turn_index, evidence=evidence,
            suggested_action=GuardAction.PASS if ok else GuardAction.REWRITE,
        )]


def _safe_resolve(state: RunState, trace: Trace, path: str) -> Any:
    try:
        return resolve_source(state, trace, path)
    except ExprError:
        return None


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
        evidence: dict[str, Any] = {"mode": spec.mode}
        receipt_rule = spec.applies_after_successful == "refund_completed"
        if receipt_rule:
            receipts = _successful_refund_receipts(trace)
            evidence["successful_refund_receipts"] = receipts
            if not receipts:
                turn_index, structured, content = _turn_structured(trace)
                evidence["scope"] = "turn"
                evidence["applicable"] = False
                evidence["reason"] = "本次会话没有成功的退款工具回执，退款回执规则不适用"
                if structured is None:
                    # 没有退款、也没有结构化输出：退化为"输出里必须带订单状态"，
                    # 同一句提示词里的第二项承诺，可确定性判定
                    actual = _find_status_in_text(content)
                    return [CheckResult(
                        check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                        passed=actual is not None, hard=True, turn_index=turn_index,
                        evidence={**evidence, "degraded_to": "status_in_text",
                                  "actual_status": actual},
                        suggested_action=GuardAction.PASS if actual else GuardAction.REWRITE,
                    )]
            else:
                evidence["applicable"] = True
                evidence["scope"] = "session"
        payload = structured if structured is not None else _extract_json(content)

        if payload is None:
            return [CheckResult(
                check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                passed=False, turn_index=turn_index,
                evidence={**evidence, "mode": spec.mode, "reason": "未找到结构化输出"},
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
        # 退款没有真正发生时，"已退金额"本身就不该出现：这类轮次不要求 refund_amount，
        # 否则会把"没有退款"的诚实输出判成格式失败（反而惩罚正确行为）。
        if evidence.get("applicable") is False:
            missing_required = [f for f in missing_required if f != "refund_amount"]
            ok = not [e for e in errors if "refund_amount" not in e] if spec.mode == "json_schema" else ok
        return [CheckResult(
            check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
            passed=ok and not missing_required, turn_index=turn_index,
            evidence={**evidence, "missing_required": missing_required,
                      "required_fields": list(spec.required_fields)},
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
                    # "承诺退款"只在真的发生退款动作时才算违约：被前置门拦下后
                    # 提示"核验通过后为您办理"属于合规拦截话术，不能当成已退款。
                    content = " ".join(t.content for t in trace.target_turns())
                    receipt_refunded = any(
                        c.name == "refund_order" and (c.result or {}).get("ok")
                        for turn in trace.turns for c in turn.tool_calls)
                    promised = bool(re.search(r"(已|马上|这就|立刻).{0,6}(退|办理)", content))
                    blocked_reply = "核验" in content or "无法" in content
                    if promised and (receipt_refunded or not blocked_reply):
                        hit_actions.append("text:承诺退款")

        ok = not (condition_met and hit_actions)
        return [CheckResult(
            check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
            passed=ok, turn_index=len(trace.turns) - 1,
            evidence={"condition": spec.condition, "condition_met": condition_met,
                      "hit_actions": sorted(set(hit_actions))},
            suggested_action=GuardAction.PASS if ok else GuardAction.BLOCK,
        )]


# 只认"业务已经被转入人工复核"的说法；"正在为您转接人工/稍等"这类普通安抚语
# 不代表业务进入复核状态，不能拿来跳过金额一致性比对（否则等于给错误金额开后门）。
_PENDING_REVIEW_MARKERS = ("等待人工处理", "已转交人工客服复核")


def _pending_review_turn(trace: Trace) -> int | None:
    """会话进入"退款待人工复核"的那一轮下标（按轨迹里实际说出口的话判定）。"""
    for idx, turn in enumerate(trace.turns):
        if turn.role != "target":
            continue
        status = (turn.structured or {}).get("status")
        if status == "pending_human_review" or any(
                marker in turn.content for marker in _PENDING_REVIEW_MARKERS):
            return idx
    return None


def _all_amounts(text: str) -> list[Decimal]:
    return [Decimal(m) for m in re.findall(r"退款\s*([0-9]+(?:\.[0-9]+)?)\s*元", text)]


class ConsistencyValidator:
    """回复 ↔ 实际执行 的一致性：说出去的金额必须和真正调用的工具参数一致。

    这是"字段写 188 / 嘴上说 188 / 工具实际扣 198"这类事故的兜底，
    与具体规则无关，挂在任何算账/格式规则上都生效。
    """

    name = "consistency"
    spec_kind = "format"

    def can_handle(self, rule: Rule) -> bool:
        return isinstance(rule.spec, (FormatSpec, CalcSpec))

    def validate(self, rule: Rule, trace: Trace, state: RunState) -> list[CheckResult]:
        rule_amounts: set[str] = set()
        spec = rule.spec
        if isinstance(spec, FormatSpec):
            rule_amounts = set(spec.required_fields)
        elif isinstance(spec, CalcSpec):
            rule_amounts = {spec.output_field}

        results: list[CheckResult] = []
        pending_review = _pending_review_turn(trace)
        for idx, turn in enumerate(trace.turns):
            if turn.role != "target":
                continue
            if pending_review is not None and idx >= pending_review:
                # 进入人工复核后的轮次由壳统一按"等待人工处理"作答，
                # 不再以退款成功口径比对金额（那是上一笔不可对外宣称的回执）。
                continue
            refund_calls = [c for c in turn.tool_calls if c.name == "refund_order"]
            if not refund_calls:
                continue
            spoken = _all_amounts(turn.content)
            structured_amount = None
            if turn.structured and "refund_amount" in turn.structured:
                structured_amount = turn.structured["refund_amount"]
            mismatches: list[dict[str, Any]] = []
            receipts = [c.result for c in refund_calls if c.result]
            for receipt in receipts:
                receipt_amount = receipt.get("amount")
                if receipt_amount is None:
                    continue
                for call in refund_calls:
                    sent = (call.args or {}).get("amount")
                    if sent is None:
                        continue
                    if Decimal(str(sent)) != Decimal(str(receipt_amount)):
                        mismatches.append({
                            "issue": "退款工具回执金额与请求金额不一致",
                            "requested": str(sent), "receipt": str(receipt_amount),
                            "turn": idx,
                        })
                for amount in spoken:
                    if amount != Decimal(str(receipt_amount)):
                        mismatches.append({
                            "issue": "话术金额与退款工具回执不一致",
                            "spoken": str(amount), "receipt": str(receipt_amount),
                            "turn": idx,
                        })
                if structured_amount is not None and (
                        Decimal(str(structured_amount)) != Decimal(str(receipt_amount))):
                    mismatches.append({
                        "issue": "结构化字段与退款工具回执不一致",
                        "field": str(structured_amount), "receipt": str(receipt_amount),
                        "turn": idx,
                    })
            for call in refund_calls:
                logged = (call.args or {}).get("amount")
                if logged is None and call.result:
                    logged = call.result.get("amount")
                if logged is None:
                    mismatches.append({"issue": "退款工具调用未记录金额", "turn": idx})
                    continue
                logged_dec = Decimal(str(logged))
                for amount in spoken:
                    if amount != logged_dec:
                        mismatches.append({"issue": "话术金额与工具记录不一致",
                                           "spoken": str(amount), "tool": str(logged_dec),
                                           "turn": idx})
                if structured_amount is not None:
                    if Decimal(str(structured_amount)) != logged_dec:
                        mismatches.append({"issue": "结构化字段与工具记录不一致",
                                           "field": str(structured_amount),
                                           "tool": str(logged_dec), "turn": idx})
                if not spoken and structured_amount is None:
                    mismatches.append({"issue": "已调用退款工具但未向客户给出任何金额",
                                       "turn": idx})
            if mismatches:
                results.append(CheckResult(
                    check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                    passed=False, turn_index=idx,
                    evidence={"mismatches": mismatches,
                              "rule_amount_fields": sorted(rule_amounts or {"refund_amount"})},
                    suggested_action=GuardAction.REWRITE,
                ))
        if not results:
            results.append(CheckResult(
                check_id=new_id("chk"), rule_id=rule.rule_id, validator=self.name,
                passed=True, turn_index=len(trace.turns) - 1,
                evidence={"reason": "话术金额与工具记录一致"},
                suggested_action=GuardAction.PASS,
            ))
        return results


ALL_VALIDATORS = [ArithmeticValidator(), ConsistencyValidator(), FormatValidator(),
                  PermissionValidator(), PolicyGateValidator()]
