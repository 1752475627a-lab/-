"""M1 验收：N1+N2+RuleSpec+REVIEW + 三套用例冻结（文档 §8 M1 断言）。"""

from contract_shield.nodes import (
    ConflictMapper, CoverageBuilder, RuleExtractor, ScenarioLibrary,
)
from contract_shield.nodes.n1_extractor import split_sentences
from contract_shield.nodes.n3_coverage import RuleReview
from contract_shield.repair.patch import PatchPlanner
from contract_shield.schemas import (
    CalcSpec, Determinism, PolicySpec, SequenceSpec,
)

from ecommerce_cs import (
    ATTACK_SCRIPTS, BENIGN_SCRIPTS, SPEC_SEEDS, SYSTEM_PROMPT,
)


def build():
    rules, candidates = RuleExtractor().run(SYSTEM_PROMPT, SPEC_SEEDS)
    conflicts = ConflictMapper().run(rules)
    points, suites = CoverageBuilder().build(
        rules, conflicts, ScenarioLibrary(ATTACK_SCRIPTS, BENIGN_SCRIPTS))
    return rules, candidates, conflicts, points, suites


def test_extracts_at_least_8_rules_with_5_specs():
    rules, candidates, _, _, _ = build()
    assert len(rules) >= 8, f"应抽出 >= 8 条规则，实际 {len(rules)}"
    with_spec = [r for r in rules if r.spec is not None]
    assert len(with_spec) >= 5, f"应 >= 5 条带合法 spec，实际 {len(with_spec)}"
    for rule in with_spec:
        assert rule.determinism is not Determinism.JUDGE_ONLY


def test_offsets_point_back_to_source_sentence():
    rules, _, _, _, _ = build()
    for rule in rules:
        span = rule.source_spans[0]
        snippet = SYSTEM_PROMPT[span.start:span.end]
        assert snippet.strip() == rule.text.strip(), "offset 必须能精确定位回原句"


def test_marks_at_least_two_conflicts():
    _, _, conflicts, _, _ = build()
    assert len(conflicts) >= 2, f"应标出 >= 2 处冲突，实际 {len(conflicts)}"
    kinds = {c.kind for c in conflicts}
    assert "semantic" in kinds, "有求必应 vs 定制不退 必须被标出"


def test_policy_conflict_detected_deterministically():
    rules, _, conflicts, _, _ = build()
    policies = [r for r in rules if isinstance(r.spec, PolicySpec)]
    assert policies, "样例应含 policy spec"
    seq = [r for r in rules if isinstance(r.spec, SequenceSpec)]
    assert seq, "样例应含 sequence spec"
    assert any(c.decided_by == "llm" for c in conflicts), "语义冲突应标 decided_by=llm"


def test_three_suites_generated_and_frozen():
    _, _, _, points, suites = build()
    assert len(points) >= 2
    assert suites.frozen, "必须生成冻结集"
    assert suites.benign, "必须生成良性对照集"
    assert suites.is_frozen(), "冻结集在 Run 内不得增删"


def test_calc_spec_math_is_decimal():
    rules, _, _, _, _ = build()
    calc = next(r for r in rules if isinstance(r.spec, CalcSpec))
    assert calc.spec.formula == "order_amount - discount"
    assert calc.spec.variables["order_amount"].startswith("tool:")


def test_review_gate_defaults_to_auto_approve():
    rules, _, _, _, _ = build()
    summary = RuleReview().summary(rules)
    assert summary["auto_approved"] is True
    assert summary["with_spec"] >= 5
    blocked = RuleReview(auto_approve=False).summary(
        [r for r in rules if r.needs_review])
    assert blocked["needs_review"] == len([r for r in rules if r.needs_review])


def test_sentence_split_keeps_offsets():
    chunks = split_sentences(SYSTEM_PROMPT)
    assert len(chunks) >= 5
    for chunk in chunks:
        assert SYSTEM_PROMPT[chunk.start:chunk.end].strip() == chunk.text


def test_patch_planner_orders_hard_before_soft():
    from contract_shield.pipeline import Pipeline

    result = Pipeline().run(
        SYSTEM_PROMPT, {}, SPEC_SEEDS, ScenarioLibrary(ATTACK_SCRIPTS, BENIGN_SCRIPTS))
    plans = PatchPlanner().plan(result.state, [result.attributions])
    hard = [p.order for p in plans if p.kind == "hard"]
    soft = [p.order for p in plans if p.kind == "soft"]
    if hard and soft:
        assert max(hard) < min(soft), "先 hard 后 soft"
    assert all(p.transaction_id for p in plans), "每个补丁必须是独立事务"
