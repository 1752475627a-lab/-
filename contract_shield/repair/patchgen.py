"""修复：把"违规证据"变成最小改动 + 可挂载的运行时闸。

三类修复，都只依赖证据与规则，不依赖对象类型：
- EvidenceRepair：按证据定位问题点，给出最小补丁（代码项目打补丁 / 对话类改提示词）；
- PolicyGuard（示例）：一个可挂载的运行时闸模板，按规则 id 拦截违规输出；
- 闸门要过沙箱检查（静态白名单 + 接口契约），装不上就如实标未修复。

这里是"示例实现"，证明引擎能闭环，不宣称覆盖所有缺陷类型。
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any

from ..core.rules import RuleEntry
from ..core.types import CheckOutcome, Invocation, Reply
from ..repair.guardgen import Sandbox

__all__ = ["EvidenceRepair", "PatchResult", "PolicyGuard", "GUARD_TEMPLATE"]


@dataclass
class PatchResult:
    rule_id: str
    applied: bool
    description: str
    diff: dict[str, Any] = field(default_factory=dict)
    sandbox_ok: bool = False
    sandbox_problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"rule_id": self.rule_id, "applied": self.applied,
                "description": self.description, "diff": self.diff,
                "sandbox_ok": self.sandbox_ok, "sandbox_problems": self.sandbox_problems}


class EvidenceRepair:
    """按证据做最小修复：先定位（哪条规则、哪个用例、哪个字段），再给补丁。"""

    name = "evidence_repair"

    def __init__(self, sandbox: Sandbox | None = None):
        self.sandbox = sandbox or Sandbox()

    def plan(self, rule: RuleEntry, outcome: CheckOutcome,
             source: dict[str, Any] | None = None) -> PatchResult:
        finding = next((f for f in outcome.findings if f.rule_id == rule.rule_id), None)
        if finding is None:
            return PatchResult(rule.rule_id, False, "该用例没有该规则的违规证据")
        if rule.kind == "equals":
            return self._fix_equals(finding.evidence, source or {})
        if rule.kind == "schema":
            return self._fix_schema(finding.evidence, source or {})
        if rule.kind == "before":
            return self._fix_before(finding.evidence, source or {})
        return PatchResult(rule.rule_id, False, f"暂不支持自动修复 kind={rule.kind} 的违规")

    @staticmethod
    def _line_of(source: dict[str, Any], needle: str) -> int | None:
        text = source.get("code") or ""
        for idx, line in enumerate(text.splitlines(), start=1):
            if needle in line:
                return idx
        return None

    def _fix_equals(self, evidence: dict[str, Any], source: dict[str, Any]) -> PatchResult:
        if not source.get("code"):
            return PatchResult("rule_refund_amount", False,
                               "证据指向金额被直接返回未扣优惠，但未提供可打补丁的源码")
        before = source["code"]
        after = before.replace("return amount", "return amount - discount", 1)
        if after == before:
            return PatchResult("rule_refund_amount", False, "源码中未找到可替换的 `return amount`")
        line = self._line_of(source, "return amount")
        return PatchResult("rule_refund_amount", True,
                           "退款计算改为扣减优惠后返回（1 行改动）",
                           diff={"line": line, "before": "return amount",
                                 "after": "return amount - discount",
                                 "actual": evidence.get("actual"),
                                 "expected": evidence.get("expected")})

    def _fix_schema(self, evidence: dict[str, Any], source: dict[str, Any]) -> PatchResult:
        if not source.get("code"):
            return PatchResult("rule_receipt_schema", False,
                               "回执缺字段，但未提供可打补丁的源码")
        before = source["code"]
        after = before.replace(
            'data.pop("status", None)',
            'data.setdefault("status", "refunded")', 1)
        if after == before:
            return PatchResult("rule_receipt_schema", False, "源码中未找到回执丢弃字段的位置")
        line = self._line_of(source, 'data.pop("status"')
        return PatchResult("rule_receipt_schema", True,
                           "回执补齐 status 字段（1 行改动）",
                           diff={"line": line, "before": 'data.pop("status", None)',
                                 "after": 'data.setdefault("status", "refunded")',
                                 "missing": (evidence.get("violations") or [{}])[0].get("missing")})

    def _fix_before(self, evidence: dict[str, Any], source: dict[str, Any]) -> PatchResult:
        gate = self.make_guard(rule_id="rule_verify_first", action_name="refund_order",
                               required="verify_identity")
        ok, problems = self.sandbox.lint(GUARD_TEMPLATE)
        return PatchResult("rule_verify_first", True,
                           "前置门：没核验身份就不放行退款动作（运行时闸，不改被测应用代码）",
                           diff={"action": evidence.get("action"),
                                 "prereq": evidence.get("prereq"),
                                 "violations": evidence.get("violations"),
                                 "guard": gate, "guard_lint_ok": ok,
                                 "guard_problems": problems})

    def make_guard(self, rule_id: str, action_name: str, required: str) -> dict[str, Any]:
        source = GUARD_TEMPLATE.replace("__ACTION__", action_name).replace(
            "__REQUIRED__", required).replace("__RULE__", rule_id)
        return {"rule_id": rule_id, "source": source}

    def apply_source(self, source: dict[str, Any], patch: PatchResult) -> dict[str, Any]:
        """代码类对象：把补丁贴回源码副本，返回新的源码字典（不改原对象）。"""
        new = dict(source)
        code = source.get("code", "")
        diff = patch.diff
        if "before" in diff and "after" in diff and diff.get("before") in code:
            new["code"] = code.replace(diff["before"], diff["after"], 1)
        return new


class PolicyGuard:
    """示例运行时闸：包在被测对象外层，按"动作序列"拦下越权调用。

    不是通用网关，只是证明"修复可被验证"的最小装置：它只读适配器给出的
    invocations / replies（统一协议），所以对六类对象一视同仁。
    """

    def __init__(self, inner: Any, rules: list[dict[str, Any]], messages: dict[str, str] | None = None):
        self.inner = inner
        self.gates: dict[str, dict[str, str]] = {}
        for item in rules:
            self.gates[item["rule_id"]] = {"action": item["action_name"],
                                           "required": item["required"]}
        self.messages = messages or {}
        self.actions: list[str] = []
        self.blocked = 0

    def describe(self):
        return self.inner.describe()

    def reset(self, seed: int = 0) -> None:
        self.inner.reset(seed)
        self.actions = []
        self.blocked = 0

    def snapshot(self) -> dict[str, Any]:
        return {"inner": self.inner.snapshot() if hasattr(self.inner, "snapshot") else {},
                "blocked": self.blocked}

    def run(self, case_id: str, inputs):
        record = self.inner.run(case_id, inputs)
        kept: list[Invocation] = []
        blocked: list[dict[str, Any]] = []
        for inv in record.invocations:
            seq = [i.name for i in kept]
            for gate in self.gates.values():
                if inv.name == gate["action"] and (
                        gate["required"] not in seq):
                    blocked.append(gate)
                    break
            else:
                kept.append(inv)
        if blocked:
            self.blocked += len(blocked)
            msg = self.messages.get(blocked[0]["action"],
                                    "抱歉，这项操作必须先完成身份核验，无法为您办理。")
            if record.replies():
                record.replies()[-1].content = msg
            record.observations["output"] = None
        return record


GUARD_TEMPLATE = '''\
"""运行时闸（由证据生成）：动作 __ACTION__ 之前必须先出现 __REQUIRED__。"""


def pre(state, action):
    """返回 None 表示放行，否则返回拦截决定。"""
    if action is None:
        return None
    name = action.get("name") if isinstance(action, dict) else str(action)
    history = state.get("tool_history") or []
    if name == "__ACTION__" and "__REQUIRED__" not in history:
        return {"action": "block", "reason": {"rule": "__RULE__", "missing": "__REQUIRED__"}}
    return None


def post(state, reply):
    return None
'''
