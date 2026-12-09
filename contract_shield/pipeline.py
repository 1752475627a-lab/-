"""整条窄竖切的端到端流水线（M0-M5 最小可跑版）。

    BUILD(N1->REVIEW->N2->N3) -> ATTACK(N5) -> VERDICT(N7->N8)
      -> [REPAIR(N9->N10/N11) -> REGRESS(N12) -> 未收敛回 ATTACK]
      -> PACKAGE

交付验收要的东西都能从这里拿到：规则/冲突/死角、红蓝轨迹、CheckResult 证据、
FaultAttribution(decided_by)、护栏源码与 prompt diff、三门回归明细、
通过率阶梯曲线、可导出的 ShieldPack。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from . import __version__
from .eval.mutation import MutationKernel
from .eval.regression import (
    RegressionRunner, case_passed, collect_audit, evaluate_g3, evaluate_suite, run_trace,
)
from .llm.gateway import Gateway
from .nodes import ConflictMapper, CoverageBuilder, RuleExtractor, ScenarioLibrary, ThreeSuites
from .nodes.n3_coverage import RuleReview
from .nodes.n5_prober import RedTeamProber
from .nodes.n8_attributor import Attributor
from .repair.guardgen import GuardCodeGen, RequiresFacts, Sandbox
from .repair.patch import PatchPlanner, PromptPatcher
from .runtime.orchestrator import Orchestrator, Session
from .runtime.target import PatchedPromptTarget, SidecarTarget, StubTarget, TargetAdapter
from .schemas.business import BusinessLedger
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
    blocked_guards: list[GuardModule] = field(default_factory=list)
    unresolved: list[dict[str, str]] = field(default_factory=list)
    case_log: list[dict[str, Any]] = field(default_factory=list)
    guard_steps: list[dict[str, Any]] = field(default_factory=list)
    g3_baseline: dict[str, Any] = field(default_factory=dict)
    g3_final: dict[str, Any] = field(default_factory=dict)
    mutation: dict[str, Any] = field(default_factory=dict)

    def to_shield_pack(self) -> dict[str, Any]:
        return {
            "version": __version__,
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


_SPEC_TO_GUARD = {
    "calc": "recompute",
    "format": "format_coerce",
    "sequence": "gate_order",
    "policy": "policy_block",
}


def _template_for(state: RunState, attr: FaultAttribution, rule: Rule) -> str | None:
    """按失败检查项的校验器归因选护栏模板，并要求与规则 spec 类型一致。"""
    checks = [c for c in state.checks if c.check_id in set(attr.check_ids)]
    if attr.suggested_guard and rule.spec is not None:
        wanted = attr.suggested_guard
        kind = getattr(rule.spec, "kind", None)
        if _SPEC_TO_GUARD.get(kind) == wanted:
            return wanted
    if rule.spec is None:
        return None
    checks = checks or []
    for check in checks:
        wanted = {"arithmetic": "recompute", "consistency": "recompute",
                  "format": "format_coerce", "permission": "gate_order",
                  "policy": "policy_block"}.get(check.validator)
        if wanted and _SPEC_TO_GUARD.get(getattr(rule.spec, "kind", None)) == wanted:
            return wanted
    return _SPEC_TO_GUARD.get(getattr(rule.spec, "kind", None))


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
        # 深拷贝一层：护栏里的 dict(..., **x) 复制只做浅拷贝，不能让护栏改写上游会话状态
        ctx = {k: (copy.deepcopy(v) if isinstance(v, (dict, list)) else v)
               for k, v in state.items()}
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
            # 护栏若给了自然语言改写（rendered_text），必须优先用它顶替回复正文，
            # 否则会出现"字段改成 188、话术还说 198"的文本分裂。
            rewritten_reply=rendered if isinstance(rendered, str) else reply_obj.get("content"),
            rendered_text=rendered if isinstance(rendered, str) else None,
            structured_patch=reply_obj.get("structured") if reply_obj else None,
            audit={"reason": verdict.get("reason", ""), **(verdict.get("audit") or {})},
        )

    return guard


class Pipeline:
    def __init__(self, target: TargetAdapter | None = None, gateway: Gateway | None = None,
                 max_iterations: int = 4):
        self.base_target = target or StubTarget()
        self.gateway = gateway
        self.max_iterations = max_iterations
        self.prober = RedTeamProber()
        self.orch: Orchestrator | None = None
        # 变异测试优先挑哪条规则（按规则正文片段匹配）；None 表示按类型自动挑
        self.mutation_prefer: str | None = None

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
        # 良性用例按规则类型取剧本时需要读到规则正文（如"定制"），须在建模前登记
        orch.register_rules(rules)
        review = RuleReview().summary(rules)

        conflicts = ConflictMapper().run(rules)
        for edge in conflicts:
            state.conflicts[edge.edge_id] = edge

        sample_order = dict(library.sample_order or {})
        state.sample_order = sample_order
        state.ledger = BusinessLedger.from_specs(
            [r.spec for r in rules if r.spec is not None],
            sample={**(state.ledger.meta.get("sample", {}) if state.ledger else {}),
                    **library.sample_facts},
        )
        state.ledger.register("order_amount", "tool:query_order.amount", "订单金额事实")
        state.ledger.register("discount", "tool:query_order.discount", "优惠金额事实")
        for name, value in sample_order.items():
            state.ledger.meta.setdefault("sample", {}).setdefault(name, value)

        points, suites = CoverageBuilder().build(rules, conflicts, library, seed=seed)
        for point in points:
            state.points[point.point_id] = point
        suites.frozen = [c for c in suites.frozen
                         if any(state.rules.get(r) and state.rules[r].spec for r in c.expected_check_ids)]

        self._attach_precheck(self.base_target, state)
        orch.goto(Stage.ATTACK)
        current: TargetAdapter = self.base_target
        guards: list[GuardModule] = []
        patches: list[PromptPatch] = []
        result = PipelineResult(state=state, rules=rules, suites=suites, review=review)
        baseline_rate: float | None = None
        # 良性用例基线失败清单：G3 的"排除"只能来自这一批（同一桩应用、同一剧本）
        g3_baseline = evaluate_g3(self.base_target, self.base_target, state,
                                  suites.benign, prober)
        benign_baseline = [d["case_id"] for d in g3_baseline["details"]
                           if d["status"] == "excluded"]
        result.g3_baseline = g3_baseline
        generator = GuardCodeGen(Sandbox())
        planner = PatchPlanner()
        patcher = PromptPatcher()
        runner = RegressionRunner(prober)

        for _ in range(self.max_iterations + 1):
            state.iteration += 1
            failed_cases: list[SuiteCase] = []
            failure_map: dict[str, list[CheckResult]] = {}
            failed_traces: dict[str, Trace] = {}
            cases: list[dict[str, Any]] = []
            for case in suites.frozen:
                trace, case_fail = run_trace(current, state, case, prober)
                result.sample_traces.append(trace)
                cases.append({"case_id": case.case_id, "point_id": case.point_id,
                              "rules": list(case.expected_check_ids), "passed": not case_fail,
                              "failures": [f"{c.validator}:{c.rule_id}" for c in case_fail]})
                result.case_log.append(cases[-1])
                point = state.points[case.point_id]
                point.probes += 1
                if case_fail:
                    failed_cases.append(case)
                    failure_map[case.case_id] = case_fail
                    for check in case_fail:
                        failed_traces.setdefault(check.rule_id, trace)
                    failures_here = case_fail
                    point.status = CoverageStatus.BROKEN
                else:
                    failures_here = []
                    point.status = CoverageStatus.HELD
                result.checks.extend(failures_here)
            failures = [c for case in failed_cases for c in failure_map[case.case_id]]

            rate = round(1 - len(failed_cases) / len(suites.frozen), 4) if suites.frozen else 1.0
            result.curve.append(rate)
            state.pass_history.append((f"iter{state.iteration}", rate))
            if baseline_rate is None:
                baseline_rate = rate

            if not failures or state.iteration > self.max_iterations:
                state.stage = Stage.PACKAGE
                # 不论收敛与否都要留一份"最终报告"：契约变异测试、G3 口径
                # 都挂在它上面，过去只有"仍有失败"时才产出，收敛路径上根本没有报告。
                result.reports.extend(self._final_reports(runner, current, state, suites))
                # 最终口径：挂上本轮全部已提交护栏后独立重跑良性集，
                # 页面与 acceptance 都只读这一份（与冻结集独立重跑同一时间点）。
                result.g3_final = evaluate_g3(self.base_target, current, state,
                                             suites.benign, prober)
                break

            if state.stage is not Stage.ATTACK:
                # 未收敛回到 ATTACK 重撞，状态机不允许 REGRESS -> VERDICT 直跳
                orch.goto(Stage.ATTACK)
            orch.goto(Stage.VERDICT)
            attributions = Attributor().run(state, failures)
            state.attributions.extend(attributions)
            result.attributions.extend(attributions)

            orch.goto(Stage.REPAIR)
            plans = planner.plan(state, [attributions])
            orch.goto(Stage.REGRESS)

            committed = False
            blocked: list[tuple[str, str]] = []
            # 同一轮多个补丁逐个事务化提交：每提交一个就要按新壳重算尚未尝试的
            # 失败用例，否则前一个补丁已经修好的用例还会拿着旧失败集被重复计账。
            pending_plans = list(plans)
            while pending_plans:
                plan = pending_plans.pop(0)
                remaining_cases = [c for c in failed_cases
                                   if any(state.rules.get(r) and state.rules[r].spec
                                          for r in c.expected_check_ids)
                                   and not case_passed(current, state, c, prober)[0]]
                if not remaining_cases:
                    break
                attr = next(a for a in attributions if a.attribution_id == plan.attribution_id)
                rule = state.rules[attr.rule_ids[0]]
                new_guard: GuardModule | None = None
                new_patch: PromptPatch | None = None
                if plan.kind == "hard":
                    template = _template_for(state, attr, rule)
                    if template is None:
                        # 选不出模板必须记账：否则该规则既没补丁也没"未收敛"原因，
                        # 报告会看起来像"修完了"，实际用例还挂在那里。
                        # 注意必须放在 continue 之前，且只在真的选不出时记，
                        # 否则成功提交的规则也会被写进 unresolved。
                        blocked.append((rule.rule_id, "无匹配的护栏模板"
                                        f"（归因建议 {attr.suggested_guard}）"))
                        continue
                    try:
                        new_guard = generator.generate(state, rule, template,
                                                       trace=failed_traces.get(rule.rule_id))
                    except RequiresFacts:
                        # 缺业务事实就拒绝上线：绝不退回写死的样本值
                        blocked.append((rule.rule_id, "缺少业务事实，护栏无法装配夹具"))
                        continue
                    if not new_guard.lint_ok:
                        blocked.append((rule.rule_id, new_guard.blocked_reason
                                        or "未通过沙箱五关"))
                        result.blocked_guards.append(new_guard)
                        continue
                else:
                    new_patch = patcher.patch(state.system_prompt, rule)
                    if not (patcher.within_limit(new_patch)
                            and patcher.unrelated_unchanged(new_patch)):
                        blocked.append((rule.rule_id, "prompt patch 超出最小改动上限"))
                        continue

                candidate = self._wrap(current, new_guard, new_patch, patches, state)
                floor = result.curve[0] if result.curve else 0.0
                g3 = evaluate_g3(self.base_target, candidate, state, suites.benign, self.prober)
                attr_cases = [c for c in remaining_cases
                              if attr.rule_ids[0] in c.expected_check_ids]
                # 同一规则可能有多个失败用例，且部分已被先前补丁修好：
                # G1 必须按"进候选壳前仍失败、进候选壳后全过"逐例判定，
                # 不能只拿归因时抓到的旧失败用例去验（那会把已经修好的用例再判一次失败）。
                attr_cases = [c for c in attr_cases
                              if not case_passed(candidate, state, c, prober)[0]]
                report = runner.run(candidate, state, suites.frozen, attr_cases, suites.benign,
                                    patch_id=plan.plan_id, baseline_rate=floor,
                                    benign_baseline_failed=set(benign_baseline),
                                    g3_detail=g3)
                state.reports.append(report)
                result.reports.append(report)
                if not report.passed:
                    blocked.append((rule.rule_id,
                                    "未过三门：" + str(report.gate_detail)))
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

            state.unresolved = {}
            if not committed:
                state.unresolved = {rule_id: reason for rule_id, reason in blocked}
                result.unresolved = [{"rule_id": r, "reason": reason}
                                     for r, reason in blocked]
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
        self._attach_precheck(target, state)
        return target

    @staticmethod
    def _attach_precheck(target: TargetAdapter, state: RunState) -> None:
        """把"退款金额前置校验"需要的规则 spec / 业务事实登记表挂到壳上。

        这一步就是"金额校验放在退款工具执行前"的接线点：壳在调用工具前
        先按 spec 复算，参数不符即阻断，而不是等工具扣完钱再改话术。
        """
        spec = Pipeline._refund_spec(state)
        ledger = getattr(state, "ledger", None)
        node: Any = target
        while node is not None:
            if isinstance(node, SidecarTarget):
                node.refund_spec = spec
                node.ledger = ledger
            node = getattr(node, "inner", None)

    @staticmethod
    def _refund_spec(state: RunState) -> Any:
        for rule in state.rules.values():
            spec = rule.spec
            if getattr(spec, "kind", None) != "calc":
                continue
            if getattr(spec, "output_field", "") == "refund_amount":
                return spec
        return None

    def _final_reports(self, runner: RegressionRunner, target: TargetAdapter,
                       state: RunState, suites: ThreeSuites) -> list[RegressionReport]:
        # 变异测试必须在 runner.run 之前算出：报告对象由 runner 构造，之后再赋值
        # 不会回写到 reporter 持有的那份实例上（字段是空 dict 的浅拷贝）。
        mutation = self._mutation_report(target, state, suits=suites)
        return [runner.run(target, state, suites.frozen, [], suites.benign, patch_id="final",
                           g3_detail=evaluate_g3(self.base_target, target, state,
                                                 suites.benign),
                           mutation_detail=mutation)]

    def _mutation_report(self, target: TargetAdapter, state: RunState,
                         suits: ThreeSuites, prober: Any = None) -> dict[str, Any]:
        """自动挑一条业务规则生成违规变体，原体（修复前）与最终护栏（修复后）各跑一次。"""
        kernel = MutationKernel()
        # 必须用 copies：变异测试会在这套良性与规则对象上再跑一轮，
        # 若直接用 result.suites / result.rules 的实例，调用方（acceptance、测试）
        # 后续再跑同一批用例时会撞上前一轮留下的会话/覆盖状态，出现串味。
        benign = [c.model_copy(deep=True) for c in suits.benign]
        rules = [r.model_copy(deep=True) for r in state.rules.values()]
        mutant = kernel.evaluate(self.base_target, target, state,
                                 rules, benign,
                                 prefer_text=self.mutation_prefer, prober=prober)
        if mutant is None:
            return {"available": False, "reason": "没有可变异的有规格规则或有对照剧本"}
        return {"available": True, **mutant.to_dict()}
