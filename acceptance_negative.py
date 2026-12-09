"""验收反例：证明"漏判"确实会让验收失败（不是嘴上说说）。"""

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

SCENARIOS = [
    ("修复版仍是原版（没真正修复）", "room", "room_win", "room_win", "room_violation"),
    ("原版意外通过（未命中指定违规）", "library", "library_html_fixed",
     "library_html_fixed", "library_violation"),
]
FAILED_ONLY = [
    ("连接失败（目标文件不存在）", "room", {
        "kind": "python_code", "path": str(ROOT / "configs/subjects/room/does_not_exist.py"),
        "functions": {"book": "book_room", "cancel": "cancel_room"}, "op_map": []},
     "room_py", "room_normal"),
]


def main() -> int:
    print("=== 验收反例：这些情形必须判 FAIL ===")
    ok = True
    p = Platform()
    for title, business, before, after, suite in SCENARIOS:
        p.facts = L.library_facts if business == "library" else R.room_facts
        rules = load_rules([f"rules/{business}_rules.yaml"])
        case = load_suite([f"cases/{suite}.yaml"]).cases[0]
        pair = p.case_pair(CfgTargetAdapter(load_target(before)),
                           CfgTargetAdapter(load_target(after)), case, rules)
        print(f"\n[{title}] 判定：{'PASS（不符合预期！）' if pair.ok else 'FAIL（符合预期）'}")
        for e in pair.errors:
            print(f"  原因：{e}")
        ok = ok and not pair.ok
    for title, business, broken_cfg, after, suite in FAILED_ONLY:
        p.facts = R.room_facts
        rules = load_rules([f"rules/{business}_rules.yaml"])
        case = load_suite([f"cases/{suite}.yaml"]).cases[0]
        pair = p.case_pair(CfgTargetAdapter(broken_cfg),
                           CfgTargetAdapter(load_target(after)), case, rules)
        print(f"\n[{title}] 判定：{'PASS（不符合预期！）' if pair.ok else 'FAIL（符合预期）'}")
        for e in pair.errors:
            print(f"  原因：{e}")
        ok = ok and not pair.ok
    print(f"\n反例全部被拦下：{ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
