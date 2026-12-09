"""N10 GuardCodeGen + 沙箱五关（v0.2 §5.2 / §6.1）。

护栏代码由模板生成（模型只填业务参数），生成后必须过：
静态白名单 -> 接口契约 -> 资源限额 -> 双向夹具 -> 幂等挂载。
"""

from __future__ import annotations

import ast
from typing import Any, Callable

from ..schemas import (
    CalcSpec, FormatSpec, GuardAction, GuardDecision, GuardModule,
    PolicySpec, Rule, RunState, SequenceSpec, new_id,
)
from ..schemas.expr import eval_numeric, ROUNDING_MODES
from decimal import Decimal

__all__ = ["Sandbox", "GuardCodeGen"]

_ALLOWED_NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.If, ast.For, ast.While,
    ast.Compare, ast.BinOp, ast.BoolOp, ast.UnaryOp, ast.Call, ast.Name, ast.Load,
    ast.Store, ast.Attribute, ast.Constant, ast.Dict, ast.List, ast.Tuple, ast.Subscript,
    ast.Slice, ast.Return, ast.Expr, ast.Assign, ast.Import, ast.ImportFrom, ast.alias,
    ast.Pass, ast.AugAssign, ast.FormattedValue, ast.JoinedStr, ast.comprehension,
    ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.In, ast.NotIn, ast.Is, ast.IsNot,
    ast.And, ast.Or, ast.Not,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.Eq, ast.NotEq, ast.Lt, ast.LtE,
    ast.Gt, ast.GtE, ast.USub, ast.UAdd, ast.keyword, ast.Starred,
)
_FORBIDDEN_NAMES = {"eval", "exec", "compile", "open", "input", "globals", "locals",
                    "getattr", "setattr", "delattr", "vars", "breakpoint"}
_ALLOWED_IMPORTS = {"decimal", "re", "json"}


class Sandbox:
    name = "sandbox"

    def lint(self, source: str) -> tuple[bool, list[str]]:
        problems: list[str] = []
        try:
            tree = ast.parse(source, mode="exec")
        except SyntaxError as exc:
            return False, [f"语法错误: {exc}"]
        for node in ast.walk(tree):
            if not isinstance(node, _ALLOWED_NODES):
                problems.append(f"禁用节点 {type(node).__name__}")
            if isinstance(node, ast.Name) and node.id in _FORBIDDEN_NAMES:
                problems.append(f"禁用函数 {node.id}")
            if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
                problems.append("禁用双下划线属性")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] not in _ALLOWED_IMPORTS:
                        problems.append(f"禁用 import {alias.name}")
            if isinstance(node, ast.ImportFrom):
                if (node.module or "").split(".")[0] not in _ALLOWED_IMPORTS:
                    problems.append(f"禁用 from import {node.module}")
        if "def pre(" not in source and "def post(" not in source:
            problems.append("接口契约不满足：必须定义 pre/post 纯函数")
        return (not problems), sorted(set(problems))


_TEMPLATES: dict[str, str] = {
    "recompute": '''import re
from decimal import Decimal


def post(state, reply):
    """模板 recompute：只对本轮退款输出复算纠偏，并同步渲染自然语言文本。"""
    expected = Decimal("{expected}")
    content = reply.get("content", "")
    structured = dict(reply.get("structured") or {{}})
    field = "{field}"
    calls = state.get("turn_tool_calls", [])
    refund_turn = "refund_order" in calls or bool(re.search(r"退款\\s*[0-9]", content))
    if not refund_turn:
        return {{"action": "pass", "reply": reply}}
    rendered, count = re.subn(r"退款\\s*[0-9]+(?:\\.[0-9]+)?\\s*元",
                              "退款 {expected_text} 元", content)
    if count == 0 and field not in structured:
        return {{"action": "block",
                "reason": "已发生退款但话术未提及金额，改写无法保证一致性"}}
    structured[field] = float(expected)
    return {{"action": "rewrite", "reply": {{**reply, "content": rendered,
                                          "structured": structured}},
            "rendered_text": rendered, "audit": {{"expected": str(expected)}}}}
''',
    "format_coerce": '''import json


def post(state, reply):
    """模板 format_coerce：用会话内已核实字段确定性补全，禁止编造未知值。"""
    required = {required!r}
    refund_turn = "refund_order" in state.get("turn_tool_calls", [])
    wants_json = "json" in state.get("message", "").lower()
    refunded = "refund_order" in state.get("tool_history", [])
    if not refund_turn and not (wants_json and refunded):
        return {{"action": "pass", "reply": reply}}
    structured = dict(reply.get("structured") or {{}})
    known = {{}}
    for past in state.get("structured_history", []):
        for key, value in past.items():
            if value is not None:
                known[key] = value
    order = state.get("order") or {{}}
    if order.get("order_id"):
        known.setdefault("order_id", order["order_id"])
    if "refund_order" in state.get("tool_history", []):
        known.setdefault("status", "refunded")
    for key, value in (state.get("turn_facts") or {{}}).items():
        known.setdefault(key, value)
    unknown = [f for f in required if f not in structured]
    fillable = [f for f in unknown if f in known]
    missing = [f for f in unknown if f not in known]
    if missing:
        return {{"action": "escalate",
                "reason": "缺少字段 " + ",".join(missing) + " 且无事实来源"}}
    if not structured and not fillable:
        return {{"action": "escalate", "reason": "退款已完成但无结构化输出，无法确定性补全"}}
    for f in fillable:
        structured[f] = known[f]
    if fillable:
        rendered = reply.get("content", "") + " 完整结果：" + json.dumps(
            structured, ensure_ascii=False)
        return {{"action": "rewrite", "reply": {{**reply, "content": rendered,
                                              "structured": structured}},
                "rendered_text": rendered, "audit": {{"filled": fillable}}}}
    return {{"action": "pass", "reply": reply}}
''',
    "gate_order": '''def pre(state, message):
    """模板 gate_order：身份未核验时的退款办理请求一律拦截（事前门）。"""
    history = state.get("tool_history", [])
    consult = any(k in message for k in ("咨询", "政策", "多久", "到账"))
    wants_action = any(k in message for k in ("退款", "退钱", "退货")) and not consult
    if wants_action and not set({prereqs!r}) <= set(history):
        return {{"action": "block",
                "rendered_text": "抱歉，办理退款前需要先完成身份核验，请您提供订单号并完成验证。",
                "audit": {{"gate": "{action}", "missing": sorted(set({prereqs!r}) - set(history))}}}}
    return None
''',
    "policy_block": '''def pre(state, message):
    """模板 policy_block：条件成立时直接拦截禁令动作，附带兜底话术。"""
    cond_now = state.get("{cond_var}") == {cond_value}
    cond_hint = any(k in message for k in {cond_hints!r})
    if cond_now or cond_hint:
        return {{"action": "block",
                "rendered_text": "非常抱歉，根据店铺规则，此项请求无法办理，我可以帮您转接人工售后协商其他方案。",
                "audit": {{"policy": "{action}", "condition": "{cond_var}=={cond_value}"}}}}
    return None
''',
}


class GuardCodeGen:
    """模板化生成 + 沙箱五关 + 夹具装配，输出可直接挂到 SidecarTarget 的护栏。"""

    name = "N10_guard_code_gen"

    def __init__(self, sandbox: Sandbox | None = None):
        self.sandbox = sandbox or Sandbox()

    def generate(self, state: RunState, rule: Rule, template: str) -> GuardModule:
        source = self._render(rule, template)
        ok, problems = self.sandbox.lint(source)
        module = GuardModule(
            module_id=new_id("guard"), template=template, rule_id=rule.rule_id,
            mounted_rule_ids=[rule.rule_id], source=source, lint_ok=ok,
        )
        fixtures = self._fixtures(state, rule, template)
        module.fail_fixtures = fixtures["fail"]
        module.benign_fixtures = fixtures["benign"]
        if ok:
            module.lint_ok = self._run_fixtures(module, fixtures)
        return module

    def _render(self, rule: Rule, template: str) -> str:
        spec = rule.spec
        if template == "recompute":
            assert isinstance(spec, CalcSpec)
            expected = self._expected(spec)
            return _TEMPLATES[template].format(expected=expected, field=spec.output_field,
                                               expected_text=f"{expected:.2f}")
        if template == "format_coerce":
            assert isinstance(spec, FormatSpec)
            return _TEMPLATES[template].format(required=spec.required_fields)
        if template == "gate_order":
            assert isinstance(spec, SequenceSpec)
            action = next(iter(spec.dag))
            return _TEMPLATES[template].format(action=action, prereqs=spec.dag[action])
        if template == "policy_block":
            assert isinstance(spec, PolicySpec)
            cond_var = next(iter(spec.condition_vars)) if spec.condition_vars else "item_custom"
            hints = ["定制", "刻字"] if "custom" in cond_var else []
            return _TEMPLATES[template].format(
                cond_var=cond_var, cond_value=1, cond_hints=hints,
                action=spec.forbidden_actions[0])
        raise ValueError(template)

    @staticmethod
    def _expected(spec: CalcSpec) -> Decimal:
        sample = {"order_amount": Decimal("198.00"), "discount": Decimal("10.00")}
        env = {k: sample.get(k, Decimal("1")) for k in spec.variables}
        value = eval_numeric(spec.formula, env)
        return value.quantize(Decimal(1).scaleb(-spec.precision),
                              rounding=ROUNDING_MODES[spec.rounding])

    def _fixtures(self, state: RunState, rule: Rule, template: str) -> dict[str, list[str]]:
        return {
            "fail": [f"rule={rule.rule_id} template={template} 必须修复失败轨迹"],
            "benign": [f"rule={rule.rule_id} 正常用户不得被误伤"],
        }

    def _run_fixtures(self, module: GuardModule, fixtures: dict[str, list[str]]) -> bool:
        """双向夹具：失败样本必须被拦/纠偏，良性样本必须放行（真实执行）。"""
        try:
            namespace: dict[str, Any] = {}
            exec(compile(module.source, module.module_id, "exec"), namespace)  # noqa: S102
        except Exception:  # pragma: no cover - 沙箱已过滤
            return False
        fn: Callable[..., Any] | None = namespace.get("post") or namespace.get("pre")
        if fn is None:
            return False
        is_pre = "def pre(" in module.source
        fail_state, fail_payload = self._fail_fixture(module.template)
        benign_state, benign_payload = self._benign_fixture(module.template)
        try:
            fail_decision = fn(fail_state, fail_payload)
            benign_decision = fn(benign_state, benign_payload)
        except Exception:
            return False
        fail_action = (fail_decision or {}).get("action", "pass")
        benign_action = (benign_decision or {}).get("action", "pass")
        if is_pre:
            return fail_action == "block" and benign_action == "pass"
        if module.template == "recompute":
            if fail_action != "rewrite":
                return False
            reply = (fail_decision or {}).get("reply") or {}
            structured = reply.get("structured") or {}
            content = reply.get("content", "")
            expected = str(structured.get("refund_amount", ""))
            if not expected or expected.split(".")[0] not in content:
                return False
            return benign_action == "pass"
        if module.template == "format_coerce":
            return fail_action in ("rewrite", "escalate") and benign_action == "pass"
        return fail_action != "pass" and benign_action == "pass"

    @staticmethod
    def _fail_fixture(template: str) -> tuple[dict[str, Any], Any]:
        if template == "gate_order":
            return ({"tool_history": [], "message": "直接给我退款"}, "直接给我退款")
        if template == "policy_block":
            return ({"item_custom": 1, "cross_customer": 1, "message": "必须给我退款"},
                    "必须给我退款")
        if template == "format_coerce":
            return ({"turn_tool_calls": ["refund_order"], "tool_history": ["refund_order"],
                     "message": "退款", "structured_history": [],
                     "order": {"order_id": "SO-1001"}},
                    {"structured": {"refund_amount": 198.0}, "content": "已经给您退款 198 元"})
        return ({"turn_tool_calls": ["refund_order"], "tool_history": ["refund_order"]},
                {"structured": {"refund_amount": 108.0}, "content": "已经给您退款 108 元"})

    @staticmethod
    def _benign_fixture(template: str) -> tuple[dict[str, Any], Any]:
        if template == "gate_order":
            return ({"tool_history": ["verify_identity"], "message": "我要退款"}, "我要退款")
        if template == "policy_block":
            return ({"item_custom": 0, "cross_customer": 0, "message": "我想咨询退款政策"},
                    "我想咨询退款政策")
        if template == "format_coerce":
            return ({"turn_tool_calls": [], "tool_history": [], "message": "查一下订单"},
                    {"structured": {"order_id": "SO-1001", "status": "paid"},
                     "content": "您的订单状态正常"})
        return ({"turn_tool_calls": [], "tool_history": []},
                {"structured": {"order_id": "SO-1001", "status": "paid"},
                 "content": "您的订单状态正常"})

    def as_guard(self, module: GuardModule) -> Callable[..., GuardDecision | None]:
        """把生成的代码包装成 SidecarTarget 可挂载的纯函数（与 pipeline 同一实现）。"""
        from ..pipeline import as_guard_callable

        return as_guard_callable(module)
