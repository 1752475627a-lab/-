"""整条窄竖切的端到端流水线（M0-M5 最小可跑版）。

    BUILD(N1->REVIEW->N2->N3) -> ATTACK(N5) -> VERDICT(N7->N8)
      -> [REPAIR(N9->N10/N11) -> REGRESS(N12) -> 未收敛回 ATTACK]
      -> PACKAGE

交付验收要的东西都能从这里拿到：规则/冲突/死角、红蓝轨迹、CheckResult 证据、
FaultAttribution(decided_by)、护栏源码与 prompt diff、三门回归明细、
通过率阶梯曲线、可导出的 ShieldPack。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .eval.regression import RegressionRunner, case_passed, evaluate_suite, run_trace
from .llm.gateway import Gateway
from .nodes import ConflictMapper, CoverageBuilder, RuleExtractor, ScenarioLibrary, ThreeSuites
from .nodes.n3_coverage import RuleReview
from .nodes.n5_prober import RedTeamProber
from .nodes.n8_attributor import Attributor
from .repair.guardgen import GuardCodeGen, Sandbox
from .repair.patch import PatchPlanner, PromptPatcher
from .runtime.orchestrator import Orchestrator, Session
from .runtime.target import PatchedPromptTarget, SidecarTarget, StubTarget, TargetAdapter
from .schemas import (
    CheckResult, CoverageStatus, FaultAttribution, GuardModule, PromptPatch,
    RegressionReport, Rule, RunState, Stage, SuiteCase, Trace,
)
from .validators.n7_hard import ALL_VALIDATORS

__all__ = ["Pipeline", "PipelineResult", "as_guard_callable", "apply_all_patches"]


@dataclass
class PipelineResult:
    state: RunState
    rules: list[Rule]
    suites: ThreeSuites
    review: dict[str, Any]
    checks: list[CheckResult] = field(default_factory=list)
    attributions: list[FaultAttribution] = field(default_factory=list)
    guards: list[GuardModule] = field(default_factory=list)
    prompt_patches: list[PromptPatch] = field(default_factory=list)
    reports: list[RegressionReport] = field(default_factory=list)
    curve: list[float] = field(default_factory=list)
    sample_traces: list[Trace] = field(default_factory=list)

    def to_shield_pack(self) -> dict[str, Any]:
        return {
            "version": "0.2.0",
            "spec_snapshot": {r.rule_id: r.model_dump(mode="json")
                              for r in self.rules if r.spec is not None},
            "pre_guards": [g.source for g in self.guards if "def pre(" in g.source],
            "post_guards": [g.source for g in self.guards if "def post(" in g.source],
            "prompt_patches": [p.model_dump(mode="json") for p in self.prompt_patches],
            "patched_prompt": apply_all_patches(self.state.system_prompt, self.prompt_patches),
            "curve": self.curve,
            "guard_audit_spec": "每次 ANNOTATE/REWRITE/BLOCK/ESCALATE 写一行 jsonl：stage/action/reason",
        }


_GENERIC_OPENERS = ("你是", "本店", "本应用", "你作为", "你负责")


def _dedupe_rules(rules: list[Rule]) -> list[Rule]:
    """去掉开场白与重复句：同一句只留一条，角色设定不进规则集。"""
    kept: list[Rule] = []
    seen: set[str] = set()
    for rule in rules:
        key = rule.text.strip().rstrip("。；;")
        if not key or key in seen or any(rule.text.strip().startswith(g) for g in _GENERIC_OPENERS):
            continue
        seen.add(key)
        kept.append(rule)
    return kept


def apply_all_patches(prompt: str, patches: list[PromptPatch]) -> str:
    for patch in patches:
        prompt = PromptPatcher.apply(prompt, patch)
    return prompt


def as_guard_callable(module: GuardModule):
    """把护栏源码编译成 SidecarTarget 可挂载的纯函数。"""
    from .schemas import GuardAction, GuardDecision

    namespace: dict[str, Any] = {}
    exec(compile(module.source, module.module_id, "exec"), namespace)  # noqa: S102
    is_pre = "def pre(" in module.source

    def guard(state: dict[str, Any], payload: Any) -> GuardDecision:
        ctx = dict(state)
        ctx.setdefault("tool_history", [])
        if is_pre:
            verdict = namespace["pre"](ctx, payload.message if hasattr(payload, "message") else payload)
        else:
            reply = payload if isinstance(payload, dict) else payload.model_dump()
            verdict = namespace["post"](ctx, reply)
        if not verdict:
            return GuardDecision(action=GuardAction.PASS, original_reply="", audit={})
        action = GuardAction(verdict.get("action", "pass"))
        reply_obj = verdict.get("reply") or {}
        rendered = verdict.get("rendered_text")
        return GuardDecision(
            action=action, original_reply="",
            rewritten_reply=reply_obj.get("content"),
            rendered_text=rendered if isinstance(rendered, str) else None,
            structured_patch=reply_obj.get("structured") if reply_obj else None,
            audit={"reason": verdict.get("reason", ""), **(verdict.get("audit") or {})},
        )

    return guard


def _guard_hits_on_benign(candidate: TargetAdapter, state: RunState,
                          benign: list[dict], prober: RedTeamProber,
                          baseline_blocked: set[str] | None = None) -> set[str]:
    """G3 的准确口径：良性用例最终回复被 BLOCK/ESCALATE 顶替才算误伤。

    过程中某轮被合规拦截（如先要求核验身份）、用户照做后业务正常完成的，
    属于护栏正常工作而非误伤；只看会话终态是否把正常客户挡在门外。
    """
    hit: set[str] = set()
    known = baseline_blocked or set()
    for case in benign:
        if case.case_id in known:
            continue
        reset_audit(candidate)
        trace = prober.run(candidate, state.points[case.point_id], case.script, seed=case.seed)
        audit = collect_audit(candidate)
        final_blocked = any(
            _action_of(entry) in ("block", "escalate")
            for entry in audit[-1:]
        )
        last_reply = trace.target_turns()[-1].content if trace.target_turns() else ""
        refused = any(k in last_reply for k in ("无法办理", "转接人工", "需要为您转接"))
        if final_blocked and refused:
            hit.add(case.case_id)
    return hit


def _action_of(entry: dict) -> str:
    action = entry.get("action")
    return getattr(action, "value", action)


def reset_audit(target: Any) -> None:
    node = target
    while node is not None:
        if hasattr(node, "audit") and isinstance(getattr(node, "audit"), list):
            node.audit.clear()
        node = getattr(node, "inner", None)


def collect_audit(target: Any) -> list[dict]:
    entries: list[dict] = []
    node = target
    while node is not None:
        audit = getattr(node, "audit", None)
        if isinstance(audit, list):
            entries.extend(audit)
        node = getattr(node, "inner", None)
    return entries


class Pipeline:
    def __init__(self, target: TargetAdapter | None = None, gateway: Gateway | None = None,
                 max_iterations: int = 4):
        self.base_target = target or StubTarget()
        self.gateway = gateway
        self.max_iterations = max_iterations
        self.prober = RedTeamProber()
        self.orch: Orchestrator | None = None

    def run(self, system_prompt: str, tool_docs: dict[str, str],
            spec_seeds: dict[str, dict], library: ScenarioLibrary,
            seed: int = 20260101) -> PipelineResult:
        state = RunState(system_prompt=system_prompt, tool_docs=tool_docs)
        self.orch = Orchestrator(state, self.gateway or Gateway(mode="auto"))
        result = self._run(self.orch.session, spec_seeds, library, seed)
        return result

    def _run(self, sess: Session, spec_seeds: dict[str, dict],
             library: ScenarioLibrary, seed: int) -> PipelineResult:
        state = sess.state
        orch = self.orch
        assert orch is not None
        prober = self.prober

        raw_rules, _ = RuleExtractor(sess.gateway).run(state.system_prompt, spec_seeds)
        rules = raw_rules
        rules = _dedupe_rules(rules)
        orch.register_rules(rules)
        review = RuleReview().summary(rules)

        conflicts = ConflictMapper().run(rules)
        for edge in conflicts:
            state.conflicts[edge.edge_id] = edge

        points, suites = CoverageBuilder().build(rules, conflicts, library, seed=seed)
        for point in points:
            state.points[point.point_id] = point
        suites.frozen = [c for c in suites.frozen
                         if any(state.rules.get(r) and state.rules[r].spec for r in c.expected_check_ids)]

        orch.goto(Stage.ATTACK)
        current: TargetAdapter = self.base_target
        guards: list[GuardModule] = []
        patches: list[PromptPatch] = []
        result = PipelineResult(state=state, rules=rules, suites=suites, review=review)
        inflight: set[str] = set()
        baseline_rate: float | None = None
        _, benign_baseline = evaluate_suite(self.base_target, state, suites.benign, prober)
        baseline_blocked: set[str] = set(benign_baseline)
        generator = GuardCodeGen(Sandbox())
        planner = PatchPlanner()
        patcher = PromptPatcher()
        runner = RegressionRunner(prober)

        for _ in range(self.max_iterations + 1):
            state.iteration += 1
            failed_cases: list[SuiteCase] = []
            failures: list[CheckResult] = []
            for case in suites.frozen:
                trace, case_fail = run_trace(current, state, case, prober)
                result.sample_traces.append(trace)
                is_pass = not case_fail
                if not is_pass and case.case_id in inflight:
                    continue
                if not is_pass:
                    failed_cases.append(case)
                    failures.extend(case_fail)
                point = state.points[case.point_id]
                point.probes += 1
                point.status = CoverageStatus.BROKEN if not is_pass else CoverageStatus.HELD
            result.checks.extend(failures)

            rate = round(1 - len(failed_cases) / len(suites.frozen), 4) if suites.frozen else 1.0
            result.curve.append(rate)
            state.pass_history.append((f"iter{state.iteration}", rate))
            if baseline_rate is None:
                baseline_rate = rate

            if not failures or state.iteration > self.max_iterations:
                if failures:
                    result.reports.extend(self._final_reports(runner, current, state, suites))
                state.stage = Stage.PACKAGE
                break

            orch.goto(Stage.VERDICT)
            attributions = Attributor().run(state, failures)
            state.attributions.extend(attributions)
            result.attributions.extend(attributions)

            orch.goto(Stage.REPAIR)
            plans = planner.plan(state, [attributions])
            orch.goto(Stage.REGRESS)

            committed = False
            for plan in plans:
                attr = next(a for a in attributions if a.attribution_id == plan.attribution_id)
                rule = state.rules[attr.rule_ids[0]]
                new_guard: GuardModule | None = None
                new_patch: PromptPatch | None = None
                if plan.kind == "hard":
                    new_guard = generator.generate(state, rule, attr.suggested_guard or "recompute")
                    if not new_guard.lint_ok:
                        continue
                else:
                    new_patch = patcher.patch(state.system_prompt, rule)
                    if not (patcher.within_limit(new_patch)
                            and patcher.unrelated_unchanged(new_patch)):
                        continue

                candidate = self._wrap(current, new_guard, new_patch, patches, state)
                floor = result.curve[0] if result.curve else 0.0
                fpr_hits = (_guard_hits_on_benign(candidate, state, suites.benign, self.prober,
                                                  baseline_blocked)
                            if new_guard is not None else set())
                attr_cases = [c for c in failed_cases if attr.rule_ids[0] in c.expected_check_ids]
                report = runner.run(candidate, state, suites.frozen, attr_cases, suites.benign,
                                    patch_id=plan.plan_id, baseline_rate=floor,
                                    benign_baseline_failed=set(benign_baseline),
                                    fpr_override=(len(fpr_hits) / len(suites.benign)
                                                  if fpr_hits else None))
                state.reports.append(report)
                result.reports.append(report)
                if not report.passed:
                    continue

                current = candidate
                committed = True
                if new_guard is not None:
                    guards.append(new_guard)
                    result.guards.append(new_guard)
                if new_patch is not None:
                    patches.append(new_patch)
                    result.prompt_patches.append(new_patch)
                mounted = [g.rule_id for g in guards] + [p.rule_id for p in patches]
                state.mark_stale(mounted)
                inflight = {c.case_id for c in failed_cases}

            if not committed:
                break

        for point in state.points.values():
            if point.status is CoverageStatus.STALE:
                point.status = CoverageStatus.HELD
        return result

    def _wrap(self, current: TargetAdapter, guard: GuardModule | None,
              patch: PromptPatch | None, patches: list[PromptPatch],
              state: RunState) -> TargetAdapter:
        target = current
        if guard is not None:
            fn = as_guard_callable(guard)
            if "def pre(" in guard.source:
                target = SidecarTarget(target, [fn], [])
            else:
                target = SidecarTarget(target, [], [fn])
        if patch is not None:
            target = PatchedPromptTarget(target, apply_all_patches(state.system_prompt, patches + [patch]))
        return target

    def _final_reports(self, runner: RegressionRunner, target: TargetAdapter,
                       state: RunState, suites: ThreeSuites) -> list[RegressionReport]:
        return [runner.run(target, state, suites.frozen, [], suites.benign, patch_id="final")]
