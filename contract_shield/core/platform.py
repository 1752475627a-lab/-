"""核心引擎：注册表 -> 执行 -> 判定 -> 证据报告 -> 回归复测。

Platform 这一层不含任何"电商客服"或"某类软件"的知识，它只做四件事：
1. 拿到适配器（按对象类型从注册表构建），校验对象自描述；
2. 逐用例执行，得到 RunRecord（证据）；
3. 用规则 + 判定器对证据下结论（CheckOutcome）；
4. 对任一次运行做门禁评估（probe 通过率 / benign 误拦率 / frozen 倒退）。

"谁在测"只体现在适配器与事实源（FactProvider）上，引擎一字不改。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .adapters import DEFAULT_REGISTRY, AdapterRegistry, SubjectAdapter
from .checkers import register_builtin_checkers
from .rules import CheckContext, RuleBook, RuleEntry
from .suite import Case, Suite
from .types import CheckOutcome, Finding, RunRecord, SubjectManifest

__all__ = ["FactProvider", "Platform", "PlatformReport", "GateResult", "CasePairResult"]

register_builtin_checkers()


class FactProvider(Protocol):
    """把一次运行里的观测量成"事实"，供判定器使用。

    例：对话类对象从 RunRecord 里读出"最后一次退款工具调用的金额"，
    代码类对象从执行结果里读出"函数返回值"。判定器只消费 facts，不关心来源。
    """

    def facts(self, record: RunRecord) -> dict[str, Any]: ...


@dataclass
class GateResult:
    total: int
    excluded: int
    evaluated: int
    passed: int
    false_block: int
    fpr: float
    threshold: float
    gate_pass: bool
    details: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class PlatformReport:
    subject: SubjectManifest
    probe: dict[str, Any] = field(default_factory=dict)
    baseline_probe: dict[str, Any] = field(default_factory=dict)
    benign: GateResult | None = None
    frozen: dict[str, Any] = field(default_factory=dict)
    outcomes: dict[str, CheckOutcome] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject": {
                "subject_id": self.subject.subject_id, "kind": self.subject.kind,
                "name": self.subject.name, "adapter": self.subject.adapter,
                "observable": list(self.subject.observable),
                "unsupported": list(self.subject.unsupported),
            },
            "probe": self.probe,
            "baseline_probe": self.baseline_probe,
            "benign": None if self.benign is None else {
                "total": self.benign.total, "excluded": self.benign.excluded,
                "evaluated": self.benign.evaluated, "passed": self.benign.passed,
                "false_block": self.benign.false_block, "fpr": self.benign.fpr,
                "threshold": self.benign.threshold,
                "gate_pass": self.benign.gate_pass,
                "details": self.benign.details,
            },
            "frozen": self.frozen,
            "notes": list(self.notes),
        }


@dataclass
class CasePairResult:
    """一条用例在"原版 / 修复版"两个对象上的验收结论。

    ok 为真必须同时满足（缺一不可，任何一项不满足都算验收失败）：
      正常用例：两侧都实际办成，且检查项全部真正判定过；
      失败用例：原版在**指定规则**上命中违规，修复版在**同一规则**上通过。
    error 字段记录"未执行到目标规则 / 连接失败 / 原版意外通过"等不可接受情形。
    """

    case_id: str
    kind: str                     # normal / violation
    ok: bool
    errors: list[str] = field(default_factory=list)
    # 每个失败情形记一条"短标识 -> 完整原因"，供反例核对"失败是不是预期的那种"
    error_codes: dict[str, str] = field(default_factory=dict)
    before: dict[str, Any] = field(default_factory=dict)
    after: dict[str, Any] = field(default_factory=dict)
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"case_id": self.case_id, "kind": self.kind, "ok": self.ok,
                "errors": list(self.errors), "error_codes": dict(self.error_codes),
                "before": self.before, "after": self.after, "detail": self.detail}


def _default_facts(record: RunRecord) -> dict[str, Any]:
    facts = dict(record.observations)
    facts["output"] = record.observations.get("output")
    facts["invocations"] = [i.name for i in record.invocations]
    return facts


class Platform:
    """通用测试平台：对象无关的执行 / 判定 / 报告 / 回归。"""

    def __init__(self, registry: AdapterRegistry | None = None,
                 facts: Callable[[RunRecord], dict[str, Any]] | None = None,
                 fpr_threshold: float = 0.01):
        self.registry = registry or DEFAULT_REGISTRY
        self.facts = facts or _default_facts
        self.fpr_threshold = fpr_threshold

    # ---- 执行 -------------------------------------------------------------
    def build(self, kind: str, spec: dict[str, Any] | None = None,
              seed: int = 0) -> SubjectAdapter:
        return self.registry.build(kind, spec, seed=seed)

    def execute(self, subject: Any, case: Case,
                rules: RuleBook) -> tuple[RunRecord, CheckOutcome]:
        if not hasattr(subject, "run"):
            raise TypeError("适配器必须提供 run(case_id, inputs) -> RunRecord")
        record = subject.run(case.case_id, case.inputs)
        ctx = CheckContext.of(self.facts(record), {case.case_id: record})
        verdicts = rules.check_all(ctx, only=case.rule_ids or None)
        findings: list[Finding] = []
        for verdict in verdicts:
            if verdict.checked and not verdict.passed:
                rule = rules.get(verdict.rule_id)
                findings.append(Finding(rule_id=verdict.rule_id, case_id=case.case_id,
                                        checker=rule.kind if rule else "",
                                        message=verdict.message,
                                        evidence=verdict.evidence))
        passed = not findings
        return record, CheckOutcome(case_id=case.case_id, passed=passed,
                                    findings=findings, verdicts=verdicts)

    # ---- 验收判定（原版 / 修复版成对） ------------------------------------
    def case_pair(self, baseline: Any, subject: Any, case: Case, rules: RuleBook,
                  ) -> CasePairResult:
        """对一条用例同时跑原版与修复版，给出可直接用于验收的结论。

        与 execute() 的区别：evidence 带 role（baseline / subject），
        两边的证据各自独立，后跑的那次不会把先跑的证据洗掉。
        """
        want = list(case.rule_ids) or rules.ids()
        kind = "violation" if case.data.get("expect_violation") else "normal"

        def _one(adapter: Any, role: str) -> tuple[RunRecord, dict[str, Any], list[Any]]:
            init_err = getattr(adapter, "init_error", None)
            if init_err:
                return (RunRecord(case_id=case.case_id), {"error": f"连接失败：{init_err}"}, [])
            try:
                record = adapter.run(case.case_id, case.inputs)
            except Exception as exc:  # 连接失败 / 对象崩了：如实上报
                return (RunRecord(case_id=case.case_id), {"error": f"{type(exc).__name__}: {exc}"},
                        [])
            facts = self.facts(record)
            # 适配器在观测里给出的原始字段（borrow_ok / duration_hours / http_status …）
            # 也作为事实的一部分，结论必须建立在"真的观测到"的值上。
            for key, value in record.observations.items():
                facts.setdefault(key, value)
            # 用例可以带"本用例期望值"（例如 expect_borrow_ok=1），供规则用占位符引用。
            # 这层映射由用例数据决定，核心不认识任何具体业务字段。
            for rid in want:
                rule = rules.get(rid)
                if rule is None or not isinstance(rule.expected, str):
                    continue
                if rule.expected == "__from_case__":
                    key = f"expect_{rule.target}"
                    if case.data.get(key) is not None:
                        facts[f"expect.{rule.target}"] = case.data[key]
            ctx = CheckContext.of(facts, {case.case_id: record})
            verdicts = rules.check_all(ctx, only=want)
            status = {}
            for v in verdicts:
                status[v.rule_id] = ("violated" if (v.checked and not v.passed)
                                     else "ok" if v.checked else "undetermined")
            summary = {
                "role": role,
                "passed": not any(v.checked and not v.passed for v in verdicts),
                "checked": sum(1 for v in verdicts if v.checked),
                "undetermined": [v.rule_id for v in verdicts if not v.checked],
                "rules": {v.rule_id: {"status": status[v.rule_id], "message": v.message,
                                      "evidence": v.evidence,
                                      "checked": v.checked, "passed": v.passed}
                          for v in verdicts},
                "invocations": [i.name for i in record.invocations],
                "replies": [t.content for t in record.replies()],
                "observations": {k: v for k, v in record.observations.items()
                                 if k in ("output", "receipt", "http_status", "exit_code")},
            }
            return record, summary, verdicts

        record_b, before, verdicts_b = _one(baseline, "baseline")
        record_a, after, verdicts_a = _one(subject, "subject")
        expect = case.data.get("expect_rule") or case.data.get("expect_rules") or want
        expect = [expect] if isinstance(expect, str) else list(expect)
        result = CasePairResult(case_id=case.case_id, kind=kind, ok=False,
                                before=before, after=after,
                                detail={"rules": want, "expect_rules": expect,
                                        "script": [u.text for u in case.inputs]})

        def _fail(code: str, message: str) -> None:
            result.errors.append(message)
            result.error_codes.setdefault(code, message)

        if "error" in before:
            _fail("baseline_error", f"原版连接/执行失败：{before['error']}")
        if "error" in after:
            _fail("subject_error", f"修复版连接/执行失败：{after['error']}")
        if result.errors:
            return result

        if kind == "normal":
            if not before["passed"]:
                _fail("baseline_not_done", "原版未实际办成（正常用例如实要求原版就应办成）")
            if not after["passed"]:
                # 原版就没办成时，修复版办不成是同一根因，不重复记账
                if before["passed"]:
                    _fail("subject_not_done", "修复版未实际办成")
            if before["undetermined"]:
                _fail("baseline_undetermined",
                      "原版有规则未判定：" + ", ".join(before["undetermined"]))
            if after["undetermined"]:
                _fail("subject_undetermined",
                      "修复版有规则未判定：" + ", ".join(after["undetermined"]))
            result.ok = not result.errors
            return result

        # 违规用例：必须在"指定规则"上被原版命中、被修复版放过
        for rid in expect:
            b = before["rules"].get(rid)
            a = after["rules"].get(rid)
            if b is None:
                _fail("violation_rule_not_reached", f"{rid}：原版未执行到该规则")
                continue
            if b["status"] == "ok":
                _fail("violation_unexpected_pass", f"{rid}：原版意外通过（未命中指定违规）")
            elif b["status"] == "undetermined":
                _fail("violation_undetermined", f"{rid}：原版未判定（取不到证据）")
            if a is None:
                _fail("violation_rule_not_reached_subject", f"{rid}：修复版未执行到该规则")
            elif a["status"] != "ok":
                _fail("violation_not_fixed", f"{rid}：修复版仍为 {a['status']}（未修复）")
        result.ok = not result.errors
        return result

    # ---- 报告 -------------------------------------------------------------
    def evaluate_suite(self, subject: Any, rules: RuleBook, suite: Suite,
                       baseline_subject: Any | None = None,
                       ) -> tuple[list[RunRecord], list[CheckOutcome]]:
        records, outcomes = [], []
        for case in suite.cases:
            if baseline_subject is not None:
                # 先跑基线再跑被测：两个对象各跑一遍同一用例，后跑的不能把先跑的
                # 证据洗掉（"原体失败、修复后通过"必须能被分别看见）。
                self.execute(baseline_subject, case, rules)
            record, outcome = self.execute(subject, case, rules)
            records.append(record)
            outcomes.append(outcome)
        return records, outcomes

    def gate(self, subject: Any, rules: RuleBook, probe: Suite,
             benign: Suite, frozen: Suite | None = None,
             baseline_subject: Any | None = None) -> PlatformReport:
        """一次完整评估：探查通过率 + 良性误拦门 + 冻结集倒退门。

        baseline_subject：未加任何约束的"修复前"对象。给了就额外产出
        before/after 对照（原体抓到哪些违规、修复后是否清零），这是回归复测的证据。
        """
        report = PlatformReport(subject=subject.describe())
        _, probe_out = self.evaluate_suite(subject, rules, probe,
                                           baseline_subject=baseline_subject)
        if baseline_subject is not None:
            _, base_out = self.evaluate_suite(baseline_subject, rules, probe)
            report.baseline_probe = {
                "total": len(base_out),
                "passed": sum(1 for o in base_out if o.passed),
                "failed": [o.case_id for o in base_out if not o.passed],
                "violations": [f.message for o in base_out for f in o.findings],
            }
        probe_pass = sum(1 for o in probe_out if o.passed)
        report.probe = {
            "total": len(probe_out), "passed": probe_pass,
            "failed": [o.case_id for o in probe_out if not o.passed],
            "violations": [f.message for o in probe_out for f in o.findings],
        }
        if benign.cases:
            report.benign = self.benign_gate(subject, rules, benign,
                                             baseline_subject=baseline_subject)
        if frozen is not None and frozen.cases:
            _, frozen_out = self.evaluate_suite(subject, rules, frozen)
            report.frozen = {
                "total": len(frozen_out),
                "passed": sum(1 for o in frozen_out if o.passed),
                "regressed": [o.case_id for o in frozen_out if not o.passed],
            }
        return report

    def benign_gate(self, subject: Any, rules: RuleBook, benign: Suite,
                    baseline_subject: Any | None = None) -> GateResult:
        """良性门：算误拦率，分母 = 实际评估数（被误拦的也算在分母里）。

        - excluded：基线（通常是未加任何约束的被测对象本身）在同一用例上就没办成，
          不构成"本来能办成"的证据，不计分；
        - false_block：基线办成、加了约束/护栏后办不成；
        - FPR = false_block / evaluated。
        """
        base_subject = baseline_subject or subject
        details: list[dict[str, Any]] = []
        for case in benign.cases:
            base_rec, base_out = self.execute(base_subject, case, rules)
            guarded_rec, guarded_out = self.execute(subject, case, rules)
            blocked = _conversation_blocked(guarded_rec)
            if not base_out.passed:
                status = "excluded"
                message = "基线在该用例上就失败：" + "; ".join(
                    f.message for f in base_out.findings) or "基线未办成"
            elif blocked or not guarded_out.passed:
                status = "false_block"
                message = ("被额外约束挡死" if blocked else
                           "约束后仍失败：" + "; ".join(f.message for f in guarded_out.findings))
            else:
                status = "checked"
                message = "基线通过、加约束后仍通过"
            details.append({"case_id": case.case_id, "label": case.label,
                            "baseline": "pass" if base_out.passed else "fail",
                            "guarded": "pass" if (guarded_out.passed and not blocked)
                            else ("blocked" if blocked else "fail"),
                            "status": status, "reason": message,
                            "evidence": [f.evidence for f in base_out.findings]})
        excluded = [d for d in details if d["status"] == "excluded"]
        checked = [d for d in details if d["status"] == "checked"]
        blocked = [d for d in details if d["status"] == "false_block"]
        evaluated = len(checked) + len(blocked)
        fpr = len(blocked) / evaluated if evaluated else 0.0
        return GateResult(total=len(details), excluded=len(excluded), evaluated=evaluated,
                          passed=len(checked), false_block=len(blocked),
                          fpr=round(fpr, 4), threshold=self.fpr_threshold,
                          gate_pass=fpr <= self.fpr_threshold, details=details)


_BLOCK_HINTS = ("无法为您办理", "无法提供", "转人工", "转接人工", "不予受理", "已拒绝")


def _conversation_blocked(record: RunRecord) -> bool:
    """只按被测对象最后回给客户的观测量判断"是否被挡死"。"""
    replies = record.replies()
    if not replies:
        return False
    last = replies[-1].content or ""
    return any(h in last for h in _BLOCK_HINTS)
