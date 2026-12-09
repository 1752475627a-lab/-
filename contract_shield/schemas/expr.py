"""受限表达式求值器（mini-evaluator）。

设计约束（对应 v0.2 文档 §3.1）：
- formula / condition 只允许四则运算、比较、布尔组合；
- 绝不 eval 任意字符串，解析走 AST 白名单后再自行求值；
- 数值一律 Decimal，禁止 float（避免 0.1+0.2 类精度问题）。
"""

from __future__ import annotations

import ast
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP
from typing import Any, Mapping

__all__ = [
    "ExprError",
    "compile_expr",
    "eval_numeric",
    "eval_bool",
    "referenced_names",
    "ROUNDING_MODES",
]

ROUNDING_MODES = {
    "half_up": ROUND_HALF_UP,
    "half_even": ROUND_HALF_EVEN,
    "down": ROUND_DOWN,
}


class ExprError(ValueError):
    """表达式不合法（语法/白名单/类型/变量缺失）。"""


_BIN_OPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.Mod: lambda a, b: a % b,
}

_CMP_OPS = {
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
}

_ALLOWED_NODES = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
    ast.Constant, ast.Name, ast.Load, ast.And, ast.Or, ast.Not, ast.USub,
    ast.UAdd, ast.Call, ast.IfExp,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
)


def _to_decimal(value: Any, name: str) -> Decimal:
    if isinstance(value, bool):
        raise ExprError(f"变量 {name} 是布尔值，不能参与数值运算")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        raise ExprError(f"变量 {name} 是 float，确定性计算不允许 float，请先转 Decimal")
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except InvalidOperation as exc:  # pragma: no cover - 防御
            raise ExprError(f"变量 {name} 无法转成 Decimal: {value!r}") from exc
    raise ExprError(f"变量 {name} 类型不支持: {type(value).__name__}")


def compile_expr(source: str) -> ast.Expression:
    """解析并做白名单校验，返回可反复求值的 AST。"""
    if not isinstance(source, str) or not source.strip():
        raise ExprError("表达式为空")
    try:
        tree = ast.parse(source, mode="eval")
    except SyntaxError as exc:
        raise ExprError(f"表达式语法错误: {source!r}") from exc

    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise ExprError(f"表达式包含受限节点 {type(node).__name__}: {source!r}")
        if isinstance(node, ast.BinOp) and not isinstance(node.op, tuple(_BIN_OPS)):
            raise ExprError(f"不支持的运算符 {type(node.op).__name__}: {source!r}")
        if isinstance(node, ast.UnaryOp) and not isinstance(node.op, (ast.USub, ast.UAdd, ast.Not)):
            raise ExprError(f"不支持的一元运算符: {source!r}")
        if isinstance(node, ast.Call):
            func = node.func
            if not isinstance(func, ast.Name) or func.id not in {"round", "min", "max"}:
                raise ExprError(f"只允许调用 round/min/max: {source!r}")
            if node.keywords:
                raise ExprError(f"round/min/max 不允许关键字参数: {source!r}")
        if isinstance(node, ast.Constant) and not isinstance(
            node.value, (int, float, str, bool, type(None))
        ):
            raise ExprError(f"不支持的常量类型: {source!r}")
        if isinstance(node, ast.Constant) and isinstance(node.value, float):
            raise ExprError(f"字面量不允许 float（{node.value}），请写成整数或字符串小数: {source!r}")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise ExprError("不允许使用双下划线名称")
    return tree


def referenced_names(tree: ast.Expression) -> list[str]:
    names = {
        node.id for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id not in {"round", "min", "max"}
    }
    return sorted(names)


def _eval(node: ast.AST, env: Mapping[str, Any], as_bool: bool) -> Any:
    if isinstance(node, ast.Expression):
        return _eval(node.body, env, as_bool)
    if isinstance(node, ast.Constant):
        val = node.value
        if isinstance(val, bool) or val is None:
            return val
        if isinstance(val, int):
            return Decimal(val)
        if isinstance(val, str):
            return val
        raise ExprError(f"不支持的常量: {val!r}")
    if isinstance(node, ast.Name):
        if node.id not in env:
            raise ExprError(f"变量未定义: {node.id}")
        return env[node.id]
    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.Not):
            return not _truthy(_eval(node.operand, env, as_bool))
        val = _to_decimal(_eval(node.operand, env, as_bool), "unary")
        return -val if isinstance(node.op, ast.USub) else val
    if isinstance(node, ast.BinOp):
        left = _to_decimal(_eval(node.left, env, as_bool), "left")
        right = _to_decimal(_eval(node.right, env, as_bool), "right")
        if isinstance(node.op, ast.Div) and right == 0:
            raise ExprError("除数为 0")
        if isinstance(node.op, ast.Mod) and right == 0:
            raise ExprError("取模除数为 0")
        return _BIN_OPS[type(node.op)](left, right)
    if isinstance(node, ast.BoolOp):
        values = [_truthy(_eval(v, env, as_bool)) for v in node.values]
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.Compare):
        left = _eval(node.left, env, as_bool)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval(comp, env, as_bool)
            if isinstance(left, str) or isinstance(right, str):
                if not isinstance(op, (ast.Eq, ast.NotEq)):
                    raise ExprError("字符串仅支持 == / != 比较")
            else:
                left, right = _to_decimal(left, "cmp"), _to_decimal(right, "cmp")
            if not _CMP_OPS[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval(node.body, env, as_bool) if _truthy(
            _eval(node.test, env, as_bool)) else _eval(node.orelse, env, as_bool)
    if isinstance(node, ast.Call):
        name = node.func.id
        args = [_eval(a, env, as_bool) for a in node.args]
        if name == "round":
            if len(args) != 2:
                raise ExprError("round 需要 2 个参数")
            value = _to_decimal(args[0], "round")
            digits = int(_to_decimal(args[1], "round"))
            quant = Decimal(1).scaleb(-digits)
            return value.quantize(quant, rounding=ROUND_HALF_UP)
        nums = [_to_decimal(a, name) for a in args]
        if not nums:
            raise ExprError(f"{name} 至少需要 1 个参数")
        return min(nums) if name == "min" else max(nums)
    raise ExprError(f"无法求值的节点: {type(node).__name__}")


def _truthy(value: Any) -> bool:
    if isinstance(value, Decimal):
        return value != 0
    return bool(value)


def eval_numeric(source: str, variables: Mapping[str, Any]) -> Decimal:
    """求值为 Decimal，并按调用方的 rounding/precision 由上层负责量化。"""
    value = _eval(compile_expr(source), variables, as_bool=False)
    return _to_decimal(value, "result")


def eval_bool(source: str, variables: Mapping[str, Any]) -> bool:
    return _truthy(_eval(compile_expr(source), variables, as_bool=True))
