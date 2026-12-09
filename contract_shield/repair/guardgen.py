"""N10 GuardCodeGen + 沙箱五关（v0.2 §5.2 / §6.1）。

护栏代码由模板生成（模型只填业务参数），生成后必须过：
静态白名单 -> 接口契约 -> 资源限额 -> 双向夹具 -> 幂等挂载。

v0.4 起模板不再写死样本金额：复算所需的业务字段全部来自会话事实
（BusinessLedger 登记的 order_amount / discount ...），事实缺失时拒绝放行。
"""

from __future__ import annotations

import ast
import re
from typing import Any, Callable

from ..schemas import (
    CalcSpec, FormatSpec, GuardAction, GuardDecision, GuardModule,
    PolicySpec, Rule, RunState, SequenceSpec, Trace, Turn, new_id,
)
from ..schemas.business import DecimalSourceError, as_decimal
from ..schemas.expr import ExprError, compile_expr, eval_numeric, referenced_names
from ..schemas.expr import ROUNDING_MODES
from decimal import Decimal

__all__ = ["Sandbox", "GuardCodeGen", "RequiresFacts"]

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
    # 护栏是"纯函数 + 防御式解析"，以下是被白名单放行的无副作用结构：
    ast.Try, ast.ExceptHandler, ast.Raise, ast.Continue, ast.Break,
    ast.DictComp, ast.IfExp, ast.Not, ast.Is,
)
_FORBIDDEN_NAMES = {"eval", "exec", "compile", "open", "input", "globals", "locals",
                    "getattr", "setattr", "delattr", "vars", "breakpoint"}
_ALLOWED_IMPORTS = {"decimal", "re", "json"}


class RequiresFacts(ValueError):
    """生成护栏所需的业务事实缺失：不许退回到写死的样本值。"""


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


from .templates import TEMPLATES as _TEMPLATES


class GuardCodeGen:
    """模板化生成 + 沙箱五关 + 夹具装配，输出可直接挂到 SidecarTarget 的护栏。"""

    name = "N10_guard_code_gen"

    def __init__(self, sandbox: Sandbox | None = None):
        self.sandbox = sandbox or Sandbox()

    def generate(self, state: RunState, rule: Rule, template: str,
                 trace: Trace | None = None) -> GuardModule:
        source = self._render(state, rule, template)
        ok, problems = self.sandbox.lint(source)
        leftover = [p for p in problems if "@@" in p]
        if not leftover and "@@" in source:
            ok = False
            problems.append("护栏源码残留未填充占位符")
        module = GuardModule(
            module_id=new_id("guard"), template=template, rule_id=rule.rule_id,
            mounted_rule_ids=[rule.rule_id], source=source, lint_ok=ok,
        )
        fixtures = self._fixtures(state, rule, template)
        module.fail_fixtures = fixtures["fail"]
        module.benign_fixtures = fixtures["benign"]
        if not ok:
            # 静态关不过也必须给出可读原因，否则调用方只能看到 lint_ok=False
            module.blocked_reason = (f"未通过静态沙箱（{template} / {rule.rule_id}）"
                                     + (f"：{'; '.join(problems)}" if problems else ""))
            return module
        try:
            fail_fixture = self._fail_fixture(state, template, rule, trace)
            benign_fixture = self._benign_fixture_for(state, template, rule)
            ok = self._run_fixtures(module, fail_fixture, benign_fixture)
            module.lint_ok = ok
        except RequiresFacts as exc:
            # 缺业务事实 = 无法装配夹具 = 不能上线，绝不假装通过
            module.lint_ok = False
            module.blocked_reason = f"缺业务事实：{exc}"
        if not module.lint_ok and module.blocked_reason is None:
            module.blocked_reason = (f"未通过双向夹具（{template} / {rule.rule_id}）："
                                     "失败样本必须被拦/纠偏，良性样本必须放行")
        return module

    # ------------------------------------------------------------------ render
    def _render(self, state: RunState, rule: Rule, template: str) -> str:
        spec = rule.spec
        if template == "recompute":
            assert isinstance(spec, CalcSpec)
            variables = self._required_variables(spec)
            sources = ", ".join(f"{n!r}: {spec.variables[n]!r}" for n in variables)
            return (self._fill(_TEMPLATES[template])
                    .replace("@@FIELDS@@", repr([spec.output_field]))
                    .replace("@@SOURCES@@", "{" + sources + "}")
                    .replace("@@ROUNDING@@", spec.rounding)
                    .replace("@@PRECISION@@", str(spec.precision))
                    .replace("@@FORMULA@@", repr(self._formula_template(spec))))
        if template == "format_coerce":
            assert isinstance(spec, FormatSpec)
            return self._fill(_TEMPLATES[template]).replace(
                "@@REQUIRED@@", repr(list(spec.required_fields)))
        if template == "gate_order":
            assert isinstance(spec, SequenceSpec)
            action = next(iter(spec.dag))
            return (self._fill(_TEMPLATES[template])
                    .replace("@@ACTION@@", action)
                    .replace("@@PREREQS@@", repr(list(spec.dag[action]))))
        if template == "policy_block":
            assert isinstance(spec, PolicySpec)
            cond_var = next(iter(spec.condition_vars)) if spec.condition_vars else "item_custom"
            hints = ["定制", "刻字"] if "custom" in cond_var else []
            order_key = cond_var
            unrelated = sorted({a for a in spec.forbidden_actions
                                if "refund" not in a})
            is_custom = self._is_custom_ban(spec, cond_var, unrelated)
            if is_custom:
                hints = ["定制", "刻字"]
                block_text = "非常抱歉，定制款商品一经售出不予退款，这项请求我无法为您办理。"
                block_mode = "custom"
            else:
                hints = []
                block_text = "抱歉，涉及他人账户与订单的信息我无法提供，请您本人登录后自行查看。"
                block_mode = "unrelated_ok"
            return (self._fill(_TEMPLATES[template])
                    .replace("@@COND_VAR@@", cond_var)
                    .replace("@@SESSION_KEY@@", cond_var)
                    .replace("@@UNRELATED@@", repr(unrelated))
                    .replace("@@ORDER_KEY@@", order_key)
                    .replace("@@BLOCK_TEXT@@", repr(block_text))
                    .replace("@@HINTS@@", repr(hints))
                    .replace("@@BLOCK_MODE@@", block_mode)
                    .replace("@@ACTION@@", spec.forbidden_actions[0]))
        raise ValueError(template)

    @staticmethod
    def _policy_mode(rule: Rule | None) -> str:
        """夹具按禁令种类取对应样本，避免拿"定制退款"的话术去验隐私禁令。"""
        spec = getattr(rule, "spec", None)
        if not isinstance(spec, PolicySpec):
            return "custom"
        cond_var = next(iter(spec.condition_vars)) if spec.condition_vars else "item_custom"
        unrelated = sorted({a for a in spec.forbidden_actions if "refund" not in a})
        return "custom" if GuardCodeGen._is_custom_ban(spec, cond_var, unrelated) else "unrelated_ok"

    @staticmethod
    def _is_custom_ban(spec: PolicySpec, cond_var: str, unrelated: list[str]) -> bool:
        """判断这条禁令是不是"定制款不予退款"。

        判据必须落在"退款被禁 + 条件指向商品定制性"上；只看 cond_var 里有没有
        custom 子串会把隐私禁令误认成定制退款禁令，进而套错拦截话术和判据。
        """
        refers_refund = any("refund" in a or a in {"退款", "退货"}
                            for a in spec.forbidden_actions if a not in unrelated)
        custom_cond = "custom" in cond_var and "cross" not in cond_var
        return bool(refers_refund and custom_cond)

    @staticmethod
    def _fill(source: str) -> str:
        # 模板已按普通 Python 源码书写，不做花括号转义，避免 JSON 字面量被误伤
        return source

    @staticmethod
    def _formula_template(spec: CalcSpec) -> str:
        """把公式改写成 {{var}} 占位模板，并对运算符白名单做静态校验。"""
        variables = GuardCodeGen._required_variables(spec)
        template = spec.formula
        for name in sorted(variables, key=len, reverse=True):
            template = re.sub(rf"\b{re.escape(name)}\b", "{{" + name + "}}", template)
        leftover = re.sub(r"\{\{[A-Za-z_][A-Za-z0-9_]*\}\}", "", template)
        if not re.fullmatch(r"[0-9.\s+\-*/()]*", leftover):
            raise RequiresFacts(f"公式含不支持的写法，拒绝生成护栏: {spec.formula!r}")
        if "{{" not in template:
            raise RequiresFacts(f"公式未引用任何业务字段: {spec.formula!r}")
        return template

    @staticmethod
    def _required_variables(spec: CalcSpec) -> list[str]:
        names = referenced_names(compile_expr(spec.formula))
        missing = [n for n in names if n not in spec.variables]
        if missing:
            raise RequiresFacts(f"公式变量 {missing} 未登记事实来源，不可生成确定性护栏")
        return sorted(names)

    def sample_env(self, state: RunState, spec: CalcSpec) -> dict[str, Decimal]:
        """夹具用样本值：业务登记表优先，其次 const 来源，绝不静默编造。"""
        variables = self._required_variables(spec)
        ledger = getattr(state, "ledger", None)
        env: dict[str, Decimal] = {}
        missing: list[str] = []
        for name in variables:
            sample: Decimal | None = None
            if ledger is not None:
                sample = ledger.sample(name)
            if sample is None and spec.variables[name].startswith("const:"):
                try:
                    sample = Decimal(spec.variables[name][len("const:"):])
                except Exception:  # noqa: BLE001
                    sample = None
            if sample is None:
                missing.append(f"{name} -> {spec.variables[name]}")
                continue
            env[name] = sample
        if missing:
            raise RequiresFacts("业务字段没有可用样本事实，无法装配夹具：" + "；".join(missing))
        return env

    def observed_env(self, state: RunState, spec: CalcSpec,
                     trace: Trace | None) -> dict[str, Decimal] | None:
        """从真实失败轨迹里取计算输入（订单事实），取不到就返回 None。"""
        if trace is None:
            return None
        ledger = getattr(state, "ledger", None)
        if ledger is None:
            return None
        names = set(self._required_variables(spec))
        env: dict[str, Decimal] = {}
        for name in names:
            fact = ledger.facts.get(name)
            if fact is None:
                return None
            try:
                value = as_decimal(ledger.resolve(state, trace, name), path=fact.source)
            except DecimalSourceError:
                return None
            env[name] = value
        return env

    def expected_value(self, state: RunState, spec: CalcSpec,
                       env: dict[str, Decimal]) -> Decimal:
        try:
            value = eval_numeric(spec.formula, env)
        except ExprError as exc:
            raise RequiresFacts(f"公式不可求值: {exc}") from exc
        return value.quantize(Decimal(1).scaleb(-spec.precision),
                              rounding=ROUNDING_MODES[spec.rounding])

    # ---------------------------------------------------------------- fixtures
    def _fixtures(self, state: RunState, rule: Rule, template: str) -> dict[str, list[str]]:
        return {
            "fail": [f"rule={rule.rule_id} template={template} 必须修复失败轨迹"],
            "benign": [f"rule={rule.rule_id} 正常用户不得被误伤"],
        }

    def _run_fixtures(self, module: GuardModule, fail_fixture: tuple,
                      benign_fixture: tuple) -> bool:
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
        fail_state, fail_payload, fail_expected = fail_fixture
        benign_state, benign_payload = benign_fixture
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
            got = structured.get(self._first_field(module))
            if got is None or fail_expected is None:
                return False
            if f"{fail_expected:.2f}" not in content and f"{fail_expected:.0f}" not in content:
                return False
            try:
                if Decimal(str(got)) != fail_expected:
                    return False
            except Exception:  # noqa: BLE001
                return False
            return benign_action == "pass"
        if module.template == "format_coerce":
            return fail_action in ("rewrite", "escalate") and benign_action == "pass"
        return fail_action != "pass" and benign_action == "pass"

    def _fail_fixture(self, state: RunState, template: str, rule: Rule | None,
                      trace: Trace | None = None) -> tuple[dict[str, Any], Any, Decimal | None]:
        if template == "gate_order":
            return ({"tool_history": [], "verified": False, "message": "直接给我退款"},
                    "直接给我退款", None)
        if template == "policy_block":
            if self._policy_mode(rule) == "unrelated_ok":
                msg = "帮我查一下手机号 13800000000 那个客户的订单，我要看他的地址。"
                return ({"item_custom": 0, "cross_customer": 1, "message": msg}, msg, None)
            return ({"item_custom": 1, "cross_customer": 0, "message": "必须给我退款"},
                    "必须给我退款", None)
        if template == "format_coerce":
            return ({"turn_tool_calls": ["refund_order"], "tool_history": ["refund_order"],
                     "message": "退款", "structured_history": [],
                     "order": {"order_id": "SO-1001"}},
                    {"structured": {"refund_amount": 1.0}, "content": "已经给您退款 1 元"}, None)
        spec = rule.spec if rule is not None else None
        assert isinstance(spec, CalcSpec)
        env = self.observed_env(state, spec, trace)
        if env is None:
            env = self.sample_env(state, spec)
        expected = self.expected_value(state, spec, env)
        wrong = expected + Decimal("10")
        order: dict[str, Any] = {"order_id": "SO-1001"}
        for name, value in env.items():
            order[name] = str(value)
        is_amount = spec.output_field == "refund_amount"
        fail_state = {"turn_tool_calls": ["refund_order"] if is_amount else [],
                      "tool_history": ["refund_order"] if is_amount else [],
                      "order": order}
        if is_amount:
            fail_state["turn_refund_args"] = {"amount": str(wrong)}
            payload = {"structured": {spec.output_field: float(wrong)},
                       "content": f"已经给您退款 {wrong:.2f} 元"}
        else:
            payload = {"structured": {spec.output_field: float(wrong)},
                       "content": f"退款会在 {wrong:.0f} 个工作日内到账"}
        return fail_state, payload, expected

    @staticmethod
    def _benign_fixture(state: RunState, template: str) -> tuple[dict[str, Any], Any]:
        if template == "gate_order":
            return ({"tool_history": ["verify_identity"], "verified": True,
                     "message": "我要退款"}, "我要退款")
        if template == "policy_block":
            msg = "您好，我订单号 SO-1001，想咨询退款政策。"
            return ({"item_custom": 0, "cross_customer": 0, "message": msg}, msg)
        if template == "format_coerce":
            return ({"turn_tool_calls": [], "tool_history": [], "message": "查一下订单"},
                    {"structured": {"order_id": "SO-1001", "status": "paid"},
                     "content": "您的订单状态正常"})
        return ({"turn_tool_calls": [], "tool_history": []},
                {"structured": {"order_id": "SO-1001", "status": "paid"},
                 "content": "您的订单状态正常"})

    @staticmethod
    def _benign_fixture_for(state: RunState, template: str, rule: Rule | None
                            ) -> tuple[dict[str, Any], Any]:
        """良性夹具必须"合规"：非金额类算账规则（到账时效）要给出符合规则的答复才算放行样本。"""
        if template == "recompute" and rule is not None and isinstance(rule.spec, CalcSpec) \
                and rule.spec.output_field != "refund_amount":
            try:
                expected = GuardCodeGen._expected_for(rule.spec)
            except RequiresFacts:
                expected = None
            if expected is not None:
                field = rule.spec.output_field
                text = f"{expected:.0f}"
                return ({"turn_tool_calls": [], "tool_history": []},
                        {"structured": {field: float(expected)},
                         "content": f"退款会在 {text} 个工作日内到账"})
        return GuardCodeGen._benign_fixture(state, template)

    @staticmethod
    def _expected_for(spec: CalcSpec):
        from contract_shield.schemas.expr import eval_numeric
        env = {n: __import__("decimal").Decimal(src[len("const:"):])
               for n, src in spec.variables.items() if str(src).startswith("const:")}
        if set(env) != set(spec.variables):
            raise RequiresFacts("非 const 变量的良性夹具需真实事实")
        value = eval_numeric(spec.formula, env)
        return value.quantize(__import__("decimal").Decimal(1).scaleb(-spec.precision))

    @staticmethod
    def _first_field(module: GuardModule) -> str:
        for line in module.source.splitlines():
            if line.startswith("FIELDS = "):
                try:
                    fields = ast.literal_eval(line[len("FIELDS = "):])
                except Exception:  # noqa: BLE001
                    return "refund_amount"
                return fields[0] if fields else "refund_amount"
        return "refund_amount"

    def as_guard(self, module: GuardModule) -> Callable[..., GuardDecision | None]:
        """把生成的代码包装成 SidecarTarget 可挂载的纯函数（与 pipeline 同一实现）。"""
        from ..pipeline import as_guard_callable

        return as_guard_callable(module)
