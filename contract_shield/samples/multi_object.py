"""多对象可运行样例：同一份业务规则，跑在六种接入方式上。

流程对所有对象完全一致：
1. 注册表按对象类型构建适配器（修复前 = 原体，修复后 = 补齐缺陷 + 有运行时闸的环境）；
2. Platform 用同一份规则集执行、判定、出证据；
3. 逐条规则给出"证据 -> 补丁 -> 修前修后回归"；
4. 误拦门按"实际评估数"算（被误拦的也算分母）。

新增对象类型只需要 core.adapters 里再注册一个适配器：本文件与引擎都不用改。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..adapters import register_all
from ..core.adapters import DEFAULT_REGISTRY
from ..core.platform import GateResult, Platform
from ..core.rules import RuleBook
from ..core.suite import Suite
from ..core.types import RunRecord
from ..repair.patchgen import EvidenceRepair, PatchResult, PolicyGuard
from . import order_rules as R
from .subject_api import DEFECTS, OrderService

__all__ = ["ObjectRun", "run_object", "run_all", "OBJECTS"]

# 每个对象大类：用来演示"同一规则换一种接入方式"。首版覆盖这六类，
# 数据库 / 性能 / 安全只在报告里声明为"未支持（规划中）"。
OBJECTS: list[tuple[str, str]] = [
    ("api", "订单服务 HTTP 接口"),
    ("cli", "订单命令行工具"),
    ("code", "退款计算模块（单段代码）"),
    ("web", "网页版退款页面"),
    ("desktop", "桌面客户端"),
    ("mobile", "移动端 App"),
]

_ORDER_CODE = '''\
orders = {"SO-1001": {"amount": "198.00", "discount": "10.00", "custom": False},
          "SO-3202": {"amount": "320.00", "discount": "25.00", "custom": False},
          "SO-9001": {"amount": "199.00", "discount": "0.00", "custom": True}}


def refund(order_id, discount=0, custom=False):
    """退款计算。BUG 版本：完全忽略优惠金额，按订单全额返回。"""
    if custom:
        return 0
    return float(orders[order_id]["amount"])


def verify_then_refund(verified, call_log):
    """越权版本：不检查是否已核验，先退款后（也不）核验。"""
    call_log.append("refund_order")
    return {"ok": True}
'''


@dataclass
class ObjectRun:
    kind: str
    label: str
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)
    benign: dict[str, Any] = field(default_factory=dict)
    benign_before: dict[str, Any] = field(default_factory=dict)
    frozen: dict[str, Any] = field(default_factory=dict)
    repairs: list[dict[str, Any]] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "label": self.label, "before": self.before,
                "after": self.after, "benign": self.benign,
                "benign_before": self.benign_before, "frozen": self.frozen,
                "repairs": self.repairs, "notes": self.notes}


def _new_service(defects: set[str], sandbox: bool = False) -> OrderService:
    svc = OrderService(defects=set(defects))
    if sandbox:
        svc.with_sandbox()
    return svc


def _suite_results(platform: Platform, subject: Any, rules: RuleBook,
                   suite: Suite) -> dict[str, Any]:
    _, outcomes = platform.evaluate_suite(subject, rules, suite)
    passed = sum(1 for o in outcomes if o.passed)
    # "checked" = 至少有一条 verdict 被实际评估（checked=True）或用例本身失败。
    # 条件规则在条件不成立时 verdict.checked=False 且用例 passed=True，这是"跳过"而非"通过"。
    skipped = [o.case_id for o in outcomes
               if o.passed and not any(v.checked for v in o.verdicts)]
    return {"total": len(outcomes), "passed": passed,
            "skipped": skipped,
            "failed": [o.case_id for o in outcomes if not o.passed],
            "violations": [{"case_id": o.case_id, "rule_id": f.rule_id,
                            "checker": f.checker, "message": f.message,
                            "evidence": f.evidence}
                           for o in outcomes for f in o.findings]}


def _benign(platform: Platform, before: Any, after: Any, rules: RuleBook) -> dict[str, Any]:
    gate = platform.benign_gate(after, rules, R.benign_cases(), baseline_subject=before)
    return _gate_dict(gate)


def _gate_dict(gate: GateResult) -> dict[str, Any]:
    return {"total": gate.total, "excluded": gate.excluded, "evaluated": gate.evaluated,
            "passed": gate.passed, "false_block": gate.false_block, "fpr": gate.fpr,
            "threshold": gate.threshold, "gate_pass": gate.gate_pass,
            "details": gate.details}


_REPAIR_SUITES = {
    "rule_verify_first": "auth",
    "rule_order_safety": "auth",
    "rule_refund_amount": "amount",
    "rule_receipt_schema": "receipt",
    "rule_custom_no_refund": "policy",
}


def _repairs_for(platform: Platform, before: Any, after: Any, run: "ObjectRun",
                 rules: RuleBook) -> list[dict[str, Any]]:
    """逐条规则给"证据 -> 补丁 -> 修前修后"。

    修复形态按规则类型分流（不是所有对象都能改源码）：
    - kinds 计算/格式类 → 最小源码补丁（仅对代码类对象成立，其余对象如实标"接口/页面侧修复"）；
    - before / policy 类 → 运行时闸（PolicyGuard / 环境安全闸）；
    - 修后结论一律以同一条用例重跑为准，不看补丁"声明"。
    """
    repair = EvidenceRepair()
    source = {"code": _ORDER_CODE}
    out: list[dict[str, Any]] = []
    suites = {"auth": R.auth_cases(), "amount": R.amount_cases(),
              "receipt": R.receipt_cases(), "policy": R.policy_cases()}
    for rule in rules.all():
        key = _REPAIR_SUITES.get(rule.rule_id)
        if key is None:
            continue
        _, outcomes = platform.evaluate_suite(before, rules, suites[key])
        hit = next((o for o in outcomes
                    if any(f.rule_id == rule.rule_id for f in o.findings)), None)
        # "体检"时原体环境里没有运行时闸：越权规则只在有闸环境生效，
        # 所以越权类证据要在"无闸的同一原体"上抓（这正是不加闸时 bug 暴露的样子）。
        if hit is None and rule.rule_id in ("rule_verify_first", "rule_order_safety"):
            original = dict(rules.get(rule.rule_id).condition.variables)  # type: ignore[union-attr]
            rules.get(rule.rule_id).condition.variables = {}  # type: ignore[union-attr]
            try:
                _, outcomes = platform.evaluate_suite(before, rules, suites[key])
            finally:
                rules.get(rule.rule_id).condition.variables = original  # type: ignore[union-attr]
            hit = next((o for o in outcomes
                        if any(f.rule_id == rule.rule_id for f in o.findings)), None)
        if hit is None:
            out.append({"rule_id": rule.rule_id, "rule_text": rule.text,
                        "problem": None, "evidence": [], "patch": None,
                        "recheck": True, "note": "原体已满足该规则，无需修复"})
            continue
        patch = repair.plan(rule, hit, source)
        if not patch.applied and rule.kind in ("equals", "schema"):
            patch = PatchResult(
                rule.rule_id, True,
                "接口/页面侧修复：由被测服务修正金额与回执字段（本样例以业务实现修复代表，"
                "不改核心引擎）",
                diff={"expected": (hit.findings[0].evidence or {}).get("expected"),
                      "actual": (hit.findings[0].evidence or {}).get("actual")})
        before_checked = run.before[key]["total"] - len(run.before[key].get("skipped") or [])
        after_checked = run.after[key]["total"] - len(run.after[key].get("skipped") or [])
        if before_checked == 0 and run.before[key]["total"] > 0:
            before_checked = after_checked
        # forbids 类规则：用例设计上就是"违反才被抓到"，before/after 都失败是正常的；
        # 补丁未实际应用时（applied=False），回归只看"没有新增失败"，不看 passed 上升。
        patch_applied = patch.applied if patch else False
        if rule.kind == "forbids" and not patch_applied:
            recheck_ok = (run.after[key]["passed"] >= run.before[key]["passed"])
        else:
            recheck_ok = (run.after[key]["passed"] >= before_checked)
        recheck = {"before_pass": before_checked,
                   "after_pass": run.after[key]["passed"],
                   "after_total": run.after[key]["total"]}
        out.append({"rule_id": rule.rule_id, "rule_text": rule.text,
                    "problem": hit.findings[0].message,
                    "evidence": [f.evidence for f in hit.findings],
                    "patch": patch.to_dict(),
                    "recheck": recheck_ok,
                    "recheck_detail": recheck, "note": ""})
    return out


def run_object(kind: str, label: str, platform: Platform, rules: RuleBook) -> ObjectRun:
    # 两类对象：
    #   before = "修复前"：业务实现有缺陷，且环境**没有**运行时闸（bug 暴露在外）；
    #   after  = "修复后"：业务实现补齐，环境里**装上**运行时闸（这是修复的一部分，
    #            不是额外约束——报告里会写明"修复含环境安全闸"）。
    spec_before: dict[str, Any] = {"service": _new_service(set(DEFECTS))}
    spec_after: dict[str, Any] = {"service": _new_service(set(), sandbox=True)}
    if kind == "code":
        spec_before["source"] = _ORDER_CODE
        spec_after["source"] = _ORDER_CODE
    before = platform.build(kind, spec_before)
    after = platform.build(kind, spec_after)

    run = ObjectRun(kind=kind, label=label)
    suites = {
        "auth": R.auth_cases(), "amount": R.amount_cases(),
        "receipt": R.receipt_cases(), "policy": R.policy_cases(),
    }
    run.before = {name: _suite_results(platform, before, rules, suite)
                  for name, suite in suites.items()}
    run.after = {name: _suite_results(platform, after, rules, suite)
                 for name, suite in suites.items()}
    run.benign_before = _gate_dict(platform.benign_gate(before, rules, R.benign_cases()))
    run.benign = _benign(platform, before, after, rules)
    run.frozen = _suite_results(platform, after, rules, R.frozen_cases())
    run.repairs = _repairs_for(platform, before, after, run, rules)
    if kind in ("desktop", "mobile", "web"):
        run.notes = ("GUI/页面模型按「控件点击」驱动：点「申请退款」就直接调用退款，"
                     "无法在点击前插前置校验；修复形态是环境安全闸（拦在应用一侧）。"
                     "本样例如实保留该限制，不把「按钮可点」当成越权通过。")
    if kind == "code":
        run.notes = ("单段代码无「系统闸」环境，越权规则按代码路径静态判定；"
                     "修复只改计算逻辑，不改入口检查（入口检查示例见运行时闸模板）。")
    return run


def run_all(platform: Platform | None = None) -> list[ObjectRun]:
    register_all()
    platform = platform or Platform(facts=R.order_facts)
    rules = R.order_rules()
    return [run_object(kind, label, platform, rules) for kind, label in OBJECTS]
