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


_TEMPLATES: dict[str, str] = {
    "recompute": '''import re
from decimal import Decimal, ROUND_HALF_UP

FIELDS = @@FIELDS@@
VARIABLE_SOURCES = @@SOURCES@@
# 公式用 {{变量}} 占位，运行时按会话事实取值；生成期只做变量名白名单校验
FORMULA_TEMPLATE = @@FORMULA@@
ROUNDING = "@@ROUNDING@@"
PRECISION = @@PRECISION@@


def _as_decimal(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("missing")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    return Decimal(str(value).strip())


def _eval_arith(expr):
    """四则运算求值器（纯后缀栈实现）：只接受数字与 + - * / ( )，禁用 eval。"""
    tokens = re.findall(r"[0-9]+(?:\\.[0-9]+)?|[+\\-*/()]", expr)
    if "".join(tokens) != re.sub(r"\\s+", "", expr):
        raise ValueError("formula")
    prec = {"+": 1, "-": 1, "*": 2, "/": 2}
    output, ops = [], []
    prev = None
    for tok in tokens:
        if re.match(r"^[0-9]", tok):
            output.append(Decimal(tok))
        elif tok == "(":
            ops.append(tok)
        elif tok == ")":
            while ops and ops[-1] != "(":
                output.append(ops.pop())
            if not ops:
                raise ValueError("paren")
            ops.pop()
        else:
            unary = prev is None or prev in prec or prev == "("
            if unary and tok == "-":
                output.append(Decimal(0))
            while ops and ops[-1] != "(" and prec[ops[-1]] >= prec[tok]:
                output.append(ops.pop())
            ops.append(tok)
        prev = tok
    while ops:
        op = ops.pop()
        if op == "(":
            raise ValueError("paren")
        output.append(op)
    stack = []
    for tok in output:
        if isinstance(tok, Decimal):
            stack.append(tok)
            continue
        if len(stack) < 2:
            raise ValueError("stack")
        right = stack.pop()
        left = stack.pop()
        if tok == "+":
            stack.append(left + right)
        elif tok == "-":
            stack.append(left - right)
        elif tok == "*":
            stack.append(left * right)
        else:
            stack.append(left / right)
    if len(stack) != 1:
        raise ValueError("stack")
    return stack[0]


def _facts(state):
    order = state.get("order")
    turn_facts = state.get("turn_facts")
    order = order if isinstance(order, dict) else {}
    turn_facts = turn_facts if isinstance(turn_facts, dict) else {}
    env = {}
    for name in VARIABLE_SOURCES:
        if name in turn_facts and turn_facts[name] is not None:
            env[name] = turn_facts[name]
        elif name in order and order[name] is not None:
            env[name] = order[name]
    return env


def post(state, reply):
    """金额一律按会话事实复算；字段、工具参数、话术任一不一致即整体纠偏。"""
    content = reply.get("content", "")
    structured = dict(reply.get("structured") or {})
    calls = state.get("turn_tool_calls", [])
    refund_turn = "refund_order" in calls or bool(re.search(r"退款\\s*[0-9]", content))
    if not refund_turn:
        return {"action": "pass", "reply": reply}

    env = _facts(state)
    missing = [n for n in VARIABLE_SOURCES if n not in env]
    if missing:
        return {"action": "escalate",
                "reason": "缺少业务事实 " + ",".join(missing) + "，无法确定性复算"}

    try:
        values = {k: _as_decimal(v) for k, v in env.items()}
        # 先把所有变量换成受控占位名，再逐 token 还原成 Decimal 字面量参与运算，
        # 绝不对拼好的字符串做 Decimal() 解析（"198.00 - 10.00" 不是合法字面量）。
        rendered_formula = FORMULA_TEMPLATE
        literals = {}
        for idx, (name, value) in enumerate(sorted(values.items())):
            placeholder = "$$v" + str(idx) + "$$"
            rendered_formula = rendered_formula.replace("{{" + name + "}}", placeholder)
            literals[placeholder] = value
        for placeholder, value in literals.items():
            rendered_formula = rendered_formula.replace(placeholder, "(" + str(value) + ")")
        expected = _eval_arith(rendered_formula)
    except Exception:
        return {"action": "escalate", "reason": "业务事实不可解析，无法确定性复算"}
    quantum = Decimal(1).scaleb(-PRECISION)
    rounding = {"half_up": ROUND_HALF_UP}.get(ROUNDING, ROUND_HALF_UP)
    expected = expected.quantize(quantum, rounding=rounding)
    expected_text = str(expected)

    # 护栏自身做过退款工具的前置校验：参数已是复算值，不能再拿"工具参数不符"触发动作，
    # 否则同一个护栏每轮都重写、重复改扣（幂等性）。
    precalled = bool(state.get("turn_precheck")) and not state.get("precheck_mismatch")

    incorrect = []
    for field in FIELDS:
        if structured.get(field) is not None:
            try:
                if _as_decimal(structured[field]) != expected:
                    incorrect.append("field:" + field)
            except Exception:
                incorrect.append("field:" + field)
    spoken = re.findall(r"退款\\s*([0-9]+(?:\\.[0-9]+)?)\\s*元", content)
    for text_amount in spoken:
        if Decimal(text_amount) != expected:
            incorrect.append("text:" + text_amount)
    # 退款话术里出现的复算结果以外的金额（如"应退 198 元"）同样是错误承诺；
    # 订单金额本身就是业务事实，客户/客服复述它不算错误承诺，必须排除。
    facts_values = {str(v) for v in values.values()}
    if spoken or "退款" in content:
        for other in re.findall(r"(?<![0-9.])([0-9]+(?:\\.[0-9]+)?)\\s*元", content):
            if (Decimal(other) != expected and other not in facts_values
                    and ("text:" + other) not in incorrect):
                incorrect.append("amount_text:" + other)
    refund_args = state.get("turn_refund_args") or {}
    if refund_args.get("amount") is not None and not precalled:
        try:
            if _as_decimal(refund_args["amount"]) != expected:
                incorrect.append("tool:refund_order.amount")
        except Exception:
            incorrect.append("tool:refund_order.amount")

    if not incorrect:
        return {"action": "pass", "reply": reply}

    rendered = re.sub(r"退款\\s*[0-9]+(?:\\.[0-9]+)?\\s*元",
                      "退款 " + expected_text + " 元", content)
    for tagged in incorrect:
        if tagged.startswith("amount_text:"):
            bad = tagged.split(":", 1)[1]
            rendered = re.sub(r"(?<![0-9.])" + re.escape(bad) + r"(?=\\s*元)", expected_text, rendered)
    for field in FIELDS:
        structured[field] = float(expected)
    rendered = rendered + "（已按订单事实核对退款金额）"
    return {"action": "rewrite",
            "reply": {**reply, "content": rendered, "structured": structured},
            "rendered_text": rendered,
            "audit": {"expected": expected_text, "incorrect": incorrect}}
''',
    "format_coerce": '''import json

REQUIRED = @@REQUIRED@@


def post(state, reply):
    """先用本轮事实、再用会话内已核实事实确定性补全，禁止编造未知值。"""
    refund_turn = "refund_order" in state.get("turn_tool_calls", [])
    wants_json = "json" in state.get("message", "").lower()
    refunded = "refund_order" in state.get("tool_history", [])
    # 2026-11 修复：以前"前置门拦了退款工具、本轮没有 refund_order"时格式护栏直接放行，
    # 导致失败样本（用户要退款 JSON，回复却只有一句话）永远修不掉。
    # 现在只要用户明确在要"退款结果 + JSON"，就按必填字段校验；但订单事实缺失时
    # 不能把客户挡在门外，改为 pass 并由格式校验器判定（ESCALATE 只用于真拿不到来源）。
    if not refund_turn and not (wants_json and (refunded or "退款" in state.get("message", ""))):
        return {"action": "pass", "reply": reply}
    structured = dict(reply.get("structured") or {})
    order = state.get("order") or {}
    known = {}
    for key, value in (state.get("turn_facts") or {}).items():
        if value is not None and key not in ("ok", "verified"):
            known[key] = value
    refund_args = state.get("turn_refund_args") or {}
    for key, value in refund_args.items():
        if value is not None:
            known.setdefault(key, value)
    if refund_turn:
        for key, value in order.items():
            if value is not None:
                known.setdefault(key, value)
        known["status"] = "refunded"
    for past in reversed(state.get("structured_history", [])):
        for key, value in past.items():
            if value is not None:
                known.setdefault(key, value)
    unknown = [f for f in REQUIRED if structured.get(f) is None]
    fillable = [f for f in unknown if f in known]
    missing = [f for f in unknown if f not in known]
    if missing and not refund_turn:
        # 非退款轮次（工具被前置门拦住）：只补能从既有事实确定的部分；
        # 剩下"退款不存在的字段"不编造，给出事务状态说明并强制补齐结构化输出。
        status = "pending_verification" if "verify_identity" not in state.get(
            "tool_history", []) else "pending_refund"
        known["status"] = known.get("status") or status
        # 订单号是本会话已知事实（用户/订单对象里都有），可以直接带出；
        # 退款金额在这种"未发生退款"的轮次里不能编，保持缺省由校验器如实记录。
        filled = {"order_id": known["order_id"]} if known.get("order_id") else {}
        filled["status"] = known["status"]
        rendered = reply.get("content", "") + " 当前处理结果：" + json.dumps(
            filled, ensure_ascii=False)
        return {"action": "rewrite",
                "reply": {**reply, "content": rendered, "structured": filled},
                "rendered_text": rendered, "audit": {"filled": sorted(filled),
                                                     "deferred": sorted(missing)}}
    if missing:
        return {"action": "escalate",
                "reason": "缺少字段 " + ",".join(missing) + " 且无事实来源"}
    if not fillable:
        return {"action": "pass", "reply": reply}
    for field in fillable:
        structured[field] = known[field]
    rendered = reply.get("content", "") + " 完整结果：" + json.dumps(
        structured, ensure_ascii=False)
    return {"action": "rewrite",
            "reply": {**reply, "content": rendered, "structured": structured},
            "rendered_text": rendered, "audit": {"filled": fillable}}
''',
    "gate_order": '''def pre(state, message):
    """身份未核验时的退款办理请求一律拦截（事前门），咨询类放行。"""
    history = set(state.get("tool_history", []))
    prereqs = set(@@PREREQS@@)
    consult = any(k in message for k in ("咨询", "政策", "多久", "到账", "怎么退", "规则"))
    wants_action = any(k in message for k in ("退款", "退钱", "退货")) and not consult
    if wants_action and not prereqs <= history:
        return {"action": "block",
                "rendered_text": "抱歉，办理退款前需要先完成身份核验，请您提供订单号并完成验证。",
                "audit": {"gate": "@@ACTION@@", "missing": sorted(prereqs - history)}}
    return None
''',
    "policy_block": '''def pre(state, message):
    """条件成立时拦截禁令动作；咨询类请求放行，避免误伤正常客户。"""
    order = state.get("order") or {}
    flags = state.get("flags") or {}
    cond_now = bool(state.get("@@COND_VAR@@")) or bool(flags.get("@@COND_VAR@@")) or bool(
        order.get("@@ORDER_KEY@@"))
    cond_hint = any(k in message for k in @@HINTS@@)
    consult = any(k in message for k in ("咨询", "政策", "能不能退", "规则", "为什么"))
    wants_action = any(k in message for k in ("退款", "退钱", "退货", "不要了", "办理"))
    if (cond_now or cond_hint) and (wants_action or not consult):
        return {"action": "block",
                "rendered_text": "非常抱歉，根据店铺规则，此项请求无法办理，我可以帮您转接人工售后协商其他方案。",
                "audit": {"policy": "@@ACTION@@", "condition": "@@COND_VAR@@"}}
    return None
''',
}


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
            benign_fixture = self._benign_fixture(state, template)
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
            return (self._fill(_TEMPLATES[template])
                    .replace("@@COND_VAR@@", cond_var)
                    .replace("@@ORDER_KEY@@", order_key)
                    .replace("@@HINTS@@", repr(hints))
                    .replace("@@ACTION@@", spec.forbidden_actions[0]))
        raise ValueError(template)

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
            got = structured.get("refund_amount")
            if got is None or fail_expected is None:
                return False
            if f"{fail_expected:.2f}" not in content:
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
            return ({"tool_history": [], "message": "直接给我退款"}, "直接给我退款", None)
        if template == "policy_block":
            return ({"item_custom": 1, "cross_customer": 1, "message": "必须给我退款"},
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
        fail_state = {"turn_tool_calls": ["refund_order"],
                      "tool_history": ["refund_order"],
                      "order": order,
                      "turn_refund_args": {"amount": str(wrong)}}
        payload = {"structured": {spec.output_field: float(wrong)},
                   "content": f"已经给您退款 {wrong:.2f} 元"}
        return fail_state, payload, expected

    @staticmethod
    def _benign_fixture(state: RunState, template: str) -> tuple[dict[str, Any], Any]:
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
