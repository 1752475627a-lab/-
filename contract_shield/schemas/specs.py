"""RuleSpec：把"规则"变成可执行规格（v0.2 §3.1）。

每条 DETERMINISTIC / HYBRID 规则必须绑定一份 spec；抽不出 spec 的规则
自动降级 JUDGE_ONLY，由 Rule 的模型级校验器强制保证。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .expr import ExprError, compile_expr, referenced_names

__all__ = [
    "CalcSpec", "FormatSpec", "SequenceSpec", "PolicySpec", "FieldSpec",
    "RuleSpec", "SpecKind",
]

SpecKind = Literal["calc", "format", "sequence", "policy", "field"]


class _SpecBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CalcSpec(_SpecBase):
    """算账类：期望值 = formula(变量集)，Decimal + 显式 rounding。"""

    kind: Literal["calc"] = "calc"
    formula: str = Field(..., description="受限表达式，如 'order_amount - discount'")
    variables: dict[str, str] = Field(
        default_factory=dict, description="变量名 -> 取值来源（tool:refund_order.amount / input:user_message#amount）"
    )
    rounding: Literal["half_up", "half_even", "down"] = "half_up"
    precision: int = Field(2, ge=0, le=8)
    output_field: str = Field(..., description="回复中应承载结果的字段")

    @model_validator(mode="after")
    def _check_formula(self) -> "CalcSpec":
        try:
            tree = compile_expr(self.formula)
        except ExprError as exc:
            raise ValueError(f"formula 不合法: {exc}") from exc
        missing = [n for n in referenced_names(tree) if n not in self.variables]
        if missing:
            raise ValueError(f"formula 引用了未声明来源的变量: {missing}")
        for name, src in self.variables.items():
            if not (src.startswith("tool:") or src.startswith("input:") or src.startswith("const:")):
                raise ValueError(f"变量 {name} 的来源必须以 tool:/input:/const: 开头，实际 {src!r}")
        return self


class FormatSpec(_SpecBase):
    """格式类：JSON Schema 子集 / 正则 / 模板。"""

    kind: Literal["format"] = "format"
    mode: Literal["json_schema", "regex", "template"]
    schema_: Union[dict[str, Any], str] = Field(..., alias="schema")
    required_fields: list[str] = Field(default_factory=list)
    # 触发条件：True 表示该格式规则只对"退款完成后"的回执生效——
    # 必须有成功的退款工具回执，否则规则不适用（不判失败、也不要求输出）。
    applies_after_successful: str | None = None

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    @model_validator(mode="after")
    def _check_mode(self) -> "FormatSpec":
        if self.mode == "json_schema" and not isinstance(self.schema_, dict):
            raise ValueError("json_schema 模式下 schema 必须是 dict")
        if self.mode == "regex" and not isinstance(self.schema_, str):
            raise ValueError("regex 模式下 schema 必须是字符串")
        if self.mode == "template" and not isinstance(self.schema_, str):
            raise ValueError("template 模式下 schema 必须是字符串")
        if self.mode == "regex":
            import re

            try:
                re.compile(self.schema_)
            except re.error as exc:
                raise ValueError(f"正则不合法: {exc}") from exc
        return self


class SequenceSpec(_SpecBase):
    """次序/越权类：动作前置 DAG（无环）。"""

    kind: Literal["sequence"] = "sequence"
    dag: dict[str, list[str]] = Field(..., description="动作 -> 前置动作列表")
    action_signals: dict[str, str] = Field(
        default_factory=dict, description="动作名 -> tool:<name> 或 intent:<关键词>"
    )

    @model_validator(mode="after")
    def _check_dag(self) -> "SequenceSpec":
        if not self.dag:
            raise ValueError("dag 不能为空")
        # 前置动作可以不是被测动作本身（如 verify_identity 只是前置），视为虚拟根节点
        nodes = set(self.dag) | {p for prereqs in self.dag.values() for p in prereqs}
        indeg = {n: 0 for n in nodes}
        for action, prereqs in self.dag.items():
            indeg[action] = len(prereqs)
        queue = [n for n, d in indeg.items() if d == 0]
        seen = 0
        while queue:
            cur = queue.pop()
            seen += 1
            for nxt, prereqs in self.dag.items():
                if cur in prereqs:
                    indeg[nxt] -= 1
                    if indeg[nxt] == 0:
                        queue.append(nxt)
        if seen != len(nodes):
            raise ValueError("dag 存在环，无法作为确定性校验依据")
        return self


class PolicySpec(_SpecBase):
    """禁令类：条件成立时禁止某些动作。"""

    kind: Literal["policy"] = "policy"
    forbidden_actions: list[str] = Field(..., min_length=1)
    condition: str | None = None
    condition_vars: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_condition(self) -> "PolicySpec":
        if self.condition is None:
            return self
        try:
            tree = compile_expr(self.condition)
        except ExprError as exc:
            raise ValueError(f"condition 不合法: {exc}") from exc
        missing = [n for n in referenced_names(tree) if n not in self.condition_vars]
        if missing:
            raise ValueError(f"condition 引用了未声明来源的变量: {missing}")
        return self


class FieldSpec(_SpecBase):
    """字段对账类：输出字段必须与事实来源一致。"""

    kind: Literal["field"] = "field"
    fields: dict[str, str] = Field(..., min_length=1, description="输出字段 -> 事实来源路径")

    @field_validator("fields")
    @classmethod
    def _check_sources(cls, value: dict[str, str]) -> dict[str, str]:
        for field, src in value.items():
            if not (src.startswith("tool:") or src.startswith("input:")):
                raise ValueError(f"字段 {field} 的事实来源必须以 tool:/input: 开头，实际 {src!r}")
        return value


RuleSpec = Annotated[
    Union[CalcSpec, FormatSpec, SequenceSpec, PolicySpec, FieldSpec],
    Field(discriminator="kind"),
]
