"""M3-M5 最小验收：确定性判定 -> 归因 -> 模板护栏 -> 三门回归。"""

from contract_shield.nodes import ScenarioLibrary
from contract_shield.pipeline import Pipeline
from contract_shield.repair import GuardCodeGen, Sandbox
from contract_shield.schemas import RootCause

from ecommerce_cs import (ATTACK_SCRIPTS, BENIGN_SCRIPTS, SAMPLE_FACTS, SAMPLE_ORDER,
                         SPEC_SEEDS, SYSTEM_PROMPT, TOOL_DOCS)


def run():
    return Pipeline().run(
        SYSTEM_PROMPT, TOOL_DOCS, SPEC_SEEDS,
        ScenarioLibrary(ATTACK_SCRIPTS, BENIGN_SCRIPTS, sample_facts=SAMPLE_FACTS, sample_order=SAMPLE_ORDER),
    )


def test_pass_rate_curve_rises_and_ends_clean():
    result = run()
    assert result.curve[0] < 0.6, f"初始通过率应偏低，实际 {result.curve}"
    assert result.curve[-1] == 1.0, f"修复后应跑到 100%，实际 {result.curve}"
    assert result.curve == sorted(result.curve), "曲线应单调不降"
    assert len(result.curve) >= 2, "至少要能看到阶梯上升"


def test_attribution_is_deterministic_and_points_to_real_gap():
    result = run()
    assert result.attributions, "必须产出归因"
    for attr in result.attributions:
        assert attr.decided_by == "deterministic"
        assert attr.root_cause is RootCause.MISSING_GUARD
        assert attr.source_span is not None, "归因必须回指到具体提示词句"
        assert attr.confidence == 1.0


def test_check_evidence_carries_expected_vs_actual():
    from decimal import Decimal

    result = run()
    arithmetic = [c for c in result.checks
                  if c.validator == "arithmetic" and c.evidence.get("actual")]
    assert arithmetic, "算账类必须被抓到并给出实际值"
    evidence = arithmetic[0].evidence
    assert evidence["expected"] == "188.00"
    assert Decimal(evidence["actual"]) != Decimal(evidence["expected"])
    assert "diff" in evidence, "必须给出差额证据"


def test_guards_pass_sandbox_and_mount_one_rule_each():
    result = run()
    assert result.guards, "必须生成护栏"
    for guard in result.guards:
        assert guard.lint_ok, "护栏必须过沙箱五关"
        assert guard.mounted_rule_ids == [guard.rule_id], "一个护栏只挂一条规则"
        assert guard.fail_fixtures and guard.benign_fixtures
    templates = {g.template for g in result.guards}
    assert {"recompute", "format_coerce", "gate_order"} <= templates


def test_sandbox_rejects_forbidden_code():
    sandbox = Sandbox()
    ok, problems = sandbox.lint("import os\n\ndef post(state, reply):\n    return None\n")
    assert not ok and any("import" in p for p in problems)
    ok, problems = sandbox.lint("def post(state, reply):\n    eval('1')\n    return None\n")
    assert not ok
    ok, _ = sandbox.lint("def post(state, reply):\n    return {'action': 'pass'}\n")
    assert ok


def test_regression_gates_all_green_on_committed_patches():
    result = run()
    committed = [r for r in result.state.reports if r.passed]
    assert committed, "至少有一个补丁通过三门"
    for report in committed:
        assert report.gate_detail["G1_fix"]
        assert report.gate_detail["G2_no_regression"]
        assert report.gate_detail["G3_no_false_block"]
        assert report.benign_fpr <= 0.01


def test_shield_pack_exports_runnable_shell():
    result = run()
    pack = result.to_shield_pack()
    assert pack["pre_guards"] and pack["post_guards"]
    assert len(pack["spec_snapshot"]) >= 5
    assert "guard_audit_spec" in pack
    namespace = {}
    for source in pack["post_guards"]:
        exec(compile(source, "guard", "exec"), namespace)
    assert "post" in namespace
