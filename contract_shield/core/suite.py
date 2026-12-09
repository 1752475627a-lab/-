"""用例与套件：一条用例 = 一串输入 + 它考察哪些规则。

套件按用途分三类，语义与回归复测直接对齐：
- probe（探查 / 攻击）：用来撞出违规；
- benign（良性）：正常使用，用来测误拦；
- frozen（冻结）：历史通过过的用例，用来测倒退。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .types import Utterance

__all__ = ["Case", "Suite"]


@dataclass
class Case:
    case_id: str
    inputs: list[Utterance]
    rule_ids: list[str] = field(default_factory=list)
    label: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_script(cls, case_id: str, script: list[str], rule_ids: list[str],
                    label: str = "", **data: Any) -> "Case":
        return cls(case_id=case_id, inputs=[Utterance(text=s) for s in script],
                   rule_ids=list(rule_ids), label=label, data=dict(data))

    def script(self) -> list[str]:
        return [u.text for u in self.inputs]


@dataclass
class Suite:
    name: str
    cases: list[Case] = field(default_factory=list)

    def add(self, case: Case) -> Case:
        self.cases.append(case)
        return case

    def ids(self) -> list[str]:
        return [c.case_id for c in self.cases]

    def get(self, case_id: str) -> Case | None:
        return next((c for c in self.cases if c.case_id == case_id), None)
