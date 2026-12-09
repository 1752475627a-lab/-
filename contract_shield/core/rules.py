"""规则管理：一条规则能被测，必须说清"考察什么、由谁判、怎么判"。

平台把规则和判定器解耦：
- 规则 = 业务要求（与对象类型无关，代码项目也会有"函数必须返回 X"这类规则）；
- 判定器（checker）= 怎么读证据并给出结论，按 kindp 注册。
这样新增测试对象只需要新增"怎么观测"，新增规则类型只需要新增"怎么判"，
两者互不牵动核心引擎。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

__all__ = [
    "RuleBook", "RuleEntry", "RuleViolation", "Condition", "CheckContext",
    "CheckReport", "CHECKERS", "register_checker", "make_rule", "check",
]


RuleKind = str
"""规则形态：equals / contains / forbids / absent / before / max_days / schema …"""

RuleSource = Literal["spec", "manual"]


@dataclass
class Condition:
    """规则生效条件：变量 -> 期望值（全部相等才生效；空表示无条件生效）。"""

    variables: dict[str, Any] = field(default_factory=dict)

    def holds(self, ctx: "CheckContext") -> bool:
        for name, expected in self.variables.items():
            actual = ctx.facts.get(name)
            if isinstance(expected, bool):
                actual = bool(actual)
            if actual != expected:
                return False
        return True


@dataclass
class RuleEntry:
    rule_id: str
    text: str
    kind: RuleKind
    # equals/contains/before：考察的目标字段/动作；forbids：禁止的动作名
    target: str = ""
    # equals：期望值（可为字符串表达式占位）；max_days：上限天数
    expected: Any = None
    condition: Condition = field(default_factory=Condition)
    # strict=True：本条规则在本轮必须被真正判定过（checked=True）。
    # 取不到证据、没执行到目标动作、条件不成立，一律判"未满足"，
    # 不再按"没判定 = 没问题"放行。验收口径由它来保证漏判不成立。
    strict: bool = False
    severity: str = "medium"
    source: RuleSource = "spec"
    notes: str = ""


@dataclass
class RuleViolation:
    rule: RuleEntry
    checker: str
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class CheckContext:
    """判定时能看到的一切：事实 + 证据。判定器不许读适配器内部状态。"""

    facts: dict[str, Any] = field(default_factory=dict)
    records: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def of(cls, facts: dict[str, Any] | None = None,
           records: dict[str, Any] | None = None) -> "CheckContext":
        return cls(facts=dict(facts or {}), records=dict(records or {}))


@dataclass
class CheckReport:
    rule_id: str
    checked: bool
    passed: bool
    message: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


_CHECKER_REGISTRY: dict[str, Callable[[RuleEntry, CheckContext], CheckReport]] = {}


def register_checker(kind: str,
                     fn: Callable[[RuleEntry, CheckContext], CheckReport]) -> None:
    _CHECKER_REGISTRY[kind] = fn


def check(rule: RuleEntry, ctx: CheckContext) -> CheckReport:
    """跑一条规则。

    strict=False（默认）：没注册判定器 / 条件不成立时如实标"未判定"，不算违规；
    strict=True：以上情况一律判未满足（passed=False），验收里必须看得见。
    """
    if not rule.condition.holds(ctx):
        return CheckReport(rule_id=rule.rule_id, checked=False,
                           passed=not rule.strict,
                           message=(f"条件不成立（{rule.condition.variables}），本条不适用"
                                    + ("（strict：未判定即未满足）" if rule.strict else "")))
    fn = _CHECKER_REGISTRY.get(rule.kind)
    if fn is None:
        return CheckReport(rule_id=rule.rule_id, checked=False,
                           passed=not rule.strict,
                           message=(f"没有 kind={rule.kind} 的判定器，本条未判定"
                                    + ("（strict：未判定即未满足）" if rule.strict else "")))
    report = fn(rule, ctx)
    if rule.strict and not report.checked:
        # 判定器自己也说"没取到证据"：strict 下不能当通过
        return CheckReport(rule_id=rule.rule_id, checked=False, passed=False,
                           message=f"{report.message}（strict：未判定即未满足）",
                           evidence=report.evidence)
    return report


class RuleBook:
    """规则集合 + 判定入口。规则可以来自 spec 自动抽取，也可以手工登记。"""

    def __init__(self, entries: list[RuleEntry] | None = None):
        self._rules: dict[str, RuleEntry] = {e.rule_id: e for e in entries or []}

    def add(self, entry: RuleEntry) -> RuleEntry:
        self._rules[entry.rule_id] = entry
        return entry

    def get(self, rule_id: str) -> RuleEntry | None:
        return self._rules.get(rule_id)

    def all(self) -> list[RuleEntry]:
        return list(self._rules.values())

    def ids(self) -> list[str]:
        return list(self._rules)

    def check_all(self, ctx: CheckContext,
                  only: list[str] | None = None) -> list[CheckReport]:
        wanted = set(only) if only else None
        out: list[CheckReport] = []
        for rule in self._rules.values():
            if wanted is not None and rule.rule_id not in wanted:
                continue
            out.append(check(rule, ctx))
        return out


CHECKERS = _CHECKER_REGISTRY


def make_rule(text: str, kind: RuleKind, *, target: str = "", expected: Any = None,
              condition: dict[str, Any] | None = None, rule_id: str | None = None,
              severity: str = "medium", notes: str = "",
              strict: bool = False) -> RuleEntry:
    rid = rule_id or "rule_" + re.sub(r"\W+", "_", text)[:16].strip("_") or "rule"
    return RuleEntry(rule_id=rid, text=text, kind=kind, target=target, expected=expected,
                     condition=Condition(dict(condition or {})), strict=strict,
                     severity=severity, notes=notes)
