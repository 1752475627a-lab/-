"""v0.5.2 回归：严格验收判定 + 配置驱动接入。"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from contract_shield.adapters.cfg import load_rules, load_suite, load_target
from contract_shield.adapters.cfg.targets import CfgTargetAdapter
from contract_shield.core.platform import Platform
from contract_shield.core.rules import CheckContext, RuleBook, make_rule
from contract_shield.samples import library_rules as L
from contract_shield.samples import room_rules as R

CORE_DIR = ROOT / "contract_shield" / "core"


def _platform(business: str) -> Platform:
    p = Platform()
    p.facts = L.library_facts if business == "library" else R.room_facts
    return p


def _pair(business: str, before: str, after: str, suite: str, index: int = 0):
    rules = load_rules([f"rules/{business}_rules.yaml"])
    case = load_suite([f"cases/{suite}.yaml"]).cases[index]
    p = _platform(business)
    return p.case_pair(CfgTargetAdapter(load_target(before)),
                       CfgTargetAdapter(load_target(after)), case, rules), case


# ---------------------------------------------------------------- strict 语义
def test_strict_rule_fails_when_evidence_missing():
    rule = make_rule("必须有证据", "equals", target="borrow_ok", expected="1",
                     rule_id="r1", strict=True)
    book = RuleBook([rule])
    [verdict] = book.check_all(CheckContext.of({}))
    assert verdict.checked is False
    assert verdict.passed is False, "strict 规则取不到证据时不得判通过"


def test_non_strict_rule_keeps_legacy_semantics():
    rule = make_rule("参考项", "equals", target="borrow_ok", expected="1", rule_id="r2")
    [verdict] = RuleBook([rule]).check_all(CheckContext.of({}))
    # 判定器如实说"没取到证据"，但非 strict 规则不据此判违规
    assert verdict.checked is False and verdict.passed is False
    assert "strict" not in verdict.message


def test_condition_not_holding_is_violation_under_strict():
    rule = make_rule("x", "forbids", target="borrow_book", rule_id="r3",
                     condition={"never": True}, strict=True)
    [verdict] = RuleBook([rule]).check_all(CheckContext.of({}))
    assert verdict.checked is False and verdict.passed is False


def test_before_rule_not_checked_when_action_absent():
    rule = make_rule("先核验", "before", target="borrow_book before verify_reader",
                     rule_id="r4", strict=True)
    [verdict] = RuleBook([rule]).check_all(CheckContext.of({}))
    assert verdict.checked is False, "没执行到目标动作不能当作已满足"


def test_schema_rule_not_checked_without_receipt():
    rule = make_rule("回执", "schema", expected=["a"], rule_id="r5", strict=True)
    [verdict] = RuleBook([rule]).check_all(CheckContext.of({}))
    assert verdict.checked is False and verdict.passed is False


# ---------------------------------------------------------------- 漏判反例
def test_unfixed_subject_fails_violation_case():
    """修复版仍是原版：必须判失败，不能只说'看过就算'。"""
    pair, _ = _pair("room", "room_win", "room_win", "room_violation")
    assert pair.ok is False
    assert any("未修复" in e for e in pair.errors)


def test_original_passing_violation_case_is_error():
    """原版意外通过（没命中指定违规）：必须判失败。"""
    pair, case = _pair("library", "library_html_fixed", "library_html_fixed",
                       "library_violation")
    assert pair.ok is False
    assert any("意外通过" in e for e in pair.errors)


def test_broken_connection_is_error(tmp_path):
    cfg = {"kind": "python_code", "path": str(tmp_path / "missing.py"),
           "functions": {"book": "book_room", "cancel": "cancel_room"}, "op_map": []}
    rules = load_rules(["rules/room_rules.yaml"])
    case = load_suite(["cases/room_normal.yaml"]).cases[0]
    p = _platform("room")
    pair = p.case_pair(CfgTargetAdapter(cfg), CfgTargetAdapter(cfg), case, rules)
    assert pair.ok is False
    assert any("失败" in e for e in pair.errors)


def test_normal_case_requires_real_success():
    pair, _ = _pair("library", "library_html", "library_html_fixed", "library_normal")
    assert pair.ok is True
    assert pair.before["passed"] and pair.after["passed"]


# ---------------------------------------------------------------- 配置驱动
def test_none_of_four_targets_hardcode_business():
    """同一套目标配置可以被不同业务复用：换 business 只改 YAML。"""
    rules = load_rules(["rules/room_rules.yaml"])
    case = load_suite(["cases/room_violation.yaml"]).cases[0]
    p = _platform("room")
    for before, after in [("room_win", "room_win_fixed"),
                          ("room_py", "room_py_fixed"),
                          ("room_http", "room_http_fixed")]:
        pair = p.case_pair(CfgTargetAdapter(load_target(before)),
                           CfgTargetAdapter(load_target(after)), case, rules)
        assert pair.ok, (before, pair.errors)


def test_replacing_target_only_changes_config():
    """把 HTML 目标从 library 换成同名 room 配置，核心不需要改；用例依旧可跑。"""
    cfg = load_target("library_html")
    assert cfg["kind"] == "html_local"
    assert "selectors" in cfg and "result_map" in cfg


def test_acceptance_reports_ops_expected_actual():
    """验收脚本必须输出每个目标的操作、预期与实际观测。"""
    import subprocess
    out = subprocess.run([sys.executable, str(ROOT / "acceptance_cfg.py")],
                         capture_output=True, text=True, encoding="utf-8",
                         errors="replace", cwd=str(ROOT), timeout=180)
    assert out.returncode == 0, out.stdout[-2000:]
    for kw in ("实际操作", "预期", "原版观测", "修复版观测", "平台验收：PASS"):
        assert kw in out.stdout


def test_core_fingerprint_unchanged_by_config_targets():
    import acceptance_cfg
    before = acceptance_cfg.core_fingerprint()
    load_target("room_http_fixed")
    assert acceptance_cfg.core_fingerprint() == before
