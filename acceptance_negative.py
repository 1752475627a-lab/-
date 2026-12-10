"""验收反例：证明"漏判"确实会让验收失败，而且失败原因必须是预期的那一种。

v0.5.3 起不再只看"有没有失败"：
  - 每种情形都写明 expect_codes（必须出现的失败原因）；
  - 判定为 FAIL 之后，再逐条核对失败原因；
  - 只要出现 expect_codes 之外的原因（例如根本跑不起来、执行失败），
    就判"原因不符"，整体验收 FAIL（退出码 1）。

这样"执行失败"不会被当成"验证成功"。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from contract_shield.adapters.cfg import load_rules, load_suite, load_target
from contract_shield.adapters.cfg.targets import CfgTargetAdapter
from contract_shield.core.platform import Platform
from contract_shield.samples import library_rules as L
from contract_shield.samples import room_rules as R

# (标题, 业务, 原版目标, 修复版目标, 用例集, 期望出现的失败原因)
SCENARIOS = [
    ("修复版仍是原版（没真正修复）", "room", "room_win", "room_win", "room_violation",
     ["violation_not_fixed"]),
    ("原版意外通过（未命中指定违规）", "library", "library_html_fixed",
     "library_html_fixed", "library_violation", ["violation_unexpected_pass"]),
    ("正常用例原版就没办成（未登录就预约）", "room", "room_win",
     "room_win_fixed", "room_normal_broken", ["baseline_not_done"]),
]
# 只有"连接失败"一种情形用内联配置（目标文件不存在）
FAILED_ONLY = [
    ("连接失败（目标文件不存在）", "room", {
        "kind": "python_code", "path": str(ROOT / "configs/subjects/room/does_not_exist.py"),
        "functions": {"book": "book_room", "cancel": "cancel_room"}, "op_map": []},
     "room_py", "room_normal", ["baseline_error"]),
]

CODE_LABEL = {
    "violation_not_fixed": "修复版仍未修复",
    "violation_unexpected_pass": "原版意外通过",
    "violation_undetermined": "原版取不到证据",
    "violation_rule_not_reached": "原版未执行到指定规则",
    "violation_rule_not_reached_subject": "修复版未执行到指定规则",
    "baseline_error": "原版连接/执行失败",
    "subject_error": "修复版连接/执行失败",
    "baseline_not_done": "原版未实际办成",
    "subject_not_done": "修复版未实际办成",
    "baseline_undetermined": "原版有规则未判定",
    "subject_undetermined": "修复版有规则未判定",
}


def _report(title: str, pair, expect_codes: list[str]) -> bool:
    codes = list(pair.error_codes)
    judged_fail = not pair.ok
    unknown = [c for c in codes if c not in expect_codes]
    missing = [c for c in expect_codes if c not in codes]
    matched = judged_fail and not unknown and not missing

    print(f"\n[{title}]")
    print(f"  判定：{'FAIL' if judged_fail else 'PASS（不符合预期！）'}")
    print(f"  期望失败原因：{', '.join(CODE_LABEL.get(c, c) for c in expect_codes)}")
    for code in codes:
        print(f"  实际原因：{CODE_LABEL.get(code, code)} —— {pair.error_codes[code]}")
    if unknown:
        print(f"  ✗ 出现预期之外的原因：{', '.join(CODE_LABEL.get(c, c) for c in unknown)}")
    if matched:
        print("  原因核对：符合预期")
    elif judged_fail:
        print("  原因核对：不符合预期（失败原因与声明不符，不能当作验证成功）")
    return matched


def main() -> int:
    print("=== 验收反例：这些情形必须判 FAIL，且失败原因必须是预期的 ===")
    ok = True
    p = Platform()
    for title, business, before, after, suite, expect_codes in SCENARIOS:
        p.facts = L.library_facts if business == "library" else R.room_facts
        rules = load_rules([f"rules/{business}_rules.yaml"])
        case = load_suite([f"cases/{suite}.yaml"]).cases[0]
        pair = p.case_pair(CfgTargetAdapter(load_target(before)),
                           CfgTargetAdapter(load_target(after)), case, rules)
        ok = _report(title, pair, expect_codes) and ok

    for title, business, broken_cfg, after, suite, expect_codes in FAILED_ONLY:
        p.facts = R.room_facts
        rules = load_rules([f"rules/{business}_rules.yaml"])
        case = load_suite([f"cases/{suite}.yaml"]).cases[0]
        pair = p.case_pair(CfgTargetAdapter(broken_cfg),
                           CfgTargetAdapter(load_target(after)), case, rules)
        ok = _report(title, pair, expect_codes) and ok

    print(f"\n反例全部被拦下且原因相符：{ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
