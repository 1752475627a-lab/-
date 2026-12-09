"""业务事实登记表（BusinessLedger）。

把"规则里出现的业务字段"和"它的事实来源"登记下来，供：
- 护栏模板取值（recompute 的 order_amount / discount 不再写死）；
- N7 字段对账校验（回复字段 / 工具参数 vs 事实来源）；
- 报告里的业务验收（按业务事项算是否通过，而不是按"当前还挂着的检查项"算）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..validators.n7_hard import resolve_source
from .state import RunState, Trace

__all__ = ["BusinessFact", "BusinessLedger", "DecimalSourceError"]


class DecimalSourceError(ValueError):
    """事实来源取不到可用数值。"""


def as_decimal(value: Any, *, path: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise DecimalSourceError(f"来源 {path} 不是数值: {value!r}")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except Exception as exc:  # noqa: BLE001
            raise DecimalSourceError(f"来源 {path} 不是可解析数值: {value!r}") from exc
    raise DecimalSourceError(f"来源 {path} 类型不支持: {type(value).__name__}")


@dataclass
class BusinessFact:
    """一条业务数值事实：变量名 + 事实来源路径（tool:/input:/const:）。"""

    name: str
    source: str
    description: str = ""


@dataclass
class BusinessLedger:
    facts: dict[str, BusinessFact] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_specs(cls, specs: list[Any], sample: dict[str, Any] | None = None,
                   ) -> "BusinessLedger":
        """从规则 spec 反推业务字段来源，样例值只用于装配夹具，绝不进护栏源码。"""
        ledger = cls(meta={"sample": dict(sample or {})})
        computed: set[str] = set()
        for spec in specs:
            if spec is None:
                continue
            kind = getattr(spec, "kind", None)
            if kind == "calc":
                for name, source in spec.variables.items():
                    ledger.register(name, source, f"规则 {spec.output_field} 的计算输入")
                computed.add(spec.output_field)
            elif kind in ("format", "field"):
                for name in getattr(spec, "required_fields", []) or []:
                    ledger.register(name, f"output:{name}", "输出必填字段")
        return ledger

    def register_outputs(self, trace: Trace) -> None:
        """用真实观测到的输出字段补登记来源，后面无样本值也可用。"""
        for turn in trace.turns:
            if turn.role != "target" or not turn.structured:
                continue
            for key, value in turn.structured.items():
                if value is None:
                    continue
                self.register(key, f"output:{key}", "观测到的输出字段")
                self.meta.setdefault("sample", {}).setdefault(key, value)

    def register(self, name: str, source: str, description: str = "",
                 *, override: bool = False) -> None:
        if name in self.facts and self.facts[name].source != source:
            if not override:
                raise ValueError(
                    f"业务字段 {name} 已登记来源 {self.facts[name].source}，"
                    f"不允许静默改绑到 {source}"
                )
            self.facts[name] = BusinessFact(name, source, description)
            return
        self.facts.setdefault(name, BusinessFact(name, source, description))

    def names(self) -> set[str]:
        return set(self.facts)

    def resolve(self, state: RunState, trace: Trace, name: str) -> Any:
        fact = self.facts[name]
        source = fact.source
        if source.startswith(("calc:", "output:")):
            field = source.split(":", 1)[1]
            for turn in reversed(trace.turns):
                if turn.role == "target" and turn.structured and field in turn.structured:
                    return turn.structured[field]
            return None
        return resolve_source(state, trace, source)

    def decimal_env(self, state: RunState, trace: Trace,
                    names: set[str]) -> dict[str, Decimal]:
        env: dict[str, Decimal] = {}
        for name in names:
            fact = self.facts.get(name)
            if fact is None:
                raise DecimalSourceError(f"业务字段 {name} 未登记事实来源，不可用于确定性计算")
            env[name] = as_decimal(self.resolve(state, trace, name), path=fact.source)
        return env

    def resolve_input(self, name: str, tool_facts: dict[str, Any]) -> Any:
        """按"变量名 -> 事实来源字段名"在工具回读结果里取值（不做样本回落）。"""
        fact = self.facts.get(name)
        if fact is None or not fact.source.startswith("tool:"):
            return None
        field_name = fact.source.rsplit(".", 1)[-1]
        return tool_facts.get(field_name)

    def probe(self, name: str, value: Any) -> Decimal | None:
        """本题的真实业务事实：有可读来源却没取到值，就是"缺事实"，绝不能回落到样本值。

        样本值只用于装配夹具与缺省订单对象，不能替客户"补"一笔优惠政策——
        否则订单缺优惠时会被按订单全额退款（真实事故）。
        """
        fact = self.facts.get(name)
        if fact is None:
            return None
        if fact.source.startswith("const:"):
            return None  # 常量不需要会话事实
        if fact.source.startswith(("calc:", "output:")):
            return None  # 输出字段本来就要等本轮产出
        if value is None:
            return Decimal("-1")  # 有来源但取不到值：表示"缺事实"，绝不用样本值顶上
        try:
            return as_decimal(value, path=fact.source)
        except DecimalSourceError:
            return Decimal("-1")

    def sample(self, name: str) -> Decimal | None:
        fact = self.facts.get(name)
        if fact is None:
            return None
        if fact.source.startswith("const:"):
            try:
                return Decimal(fact.source[len("const:"):])
            except Exception:  # noqa: BLE001
                return None
        default = self.meta.get("sample", {})
        # 样本底账优先按"规则变量名"取，再按来源字段名（订单句柄里只有 amount，
        # 规则公式里叫 order_amount）推一次：夹具装配不能因为键名不同就报"没有样本事实"。
        candidates = [name]
        if fact.source.startswith("tool:query_order."):
            candidates.append(fact.source.rsplit(".", 1)[-1])
        for key in candidates:
            raw = default.get(key)
            if raw is not None:
                try:
                    return Decimal(str(raw))
                except Exception:  # noqa: BLE001
                    continue
        return None
