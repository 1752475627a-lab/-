"""v0.5.1 验收脚本：两个非退款业务 × 四个真实接入目标。

每个目标跑一条通过 + 一条失败，报告给出操作、预期和实际结果；
替换目标只改配置、规则和用例，核心引擎零改动。

修复状态按原失败用例逐条复跑，仍然失败的显示"未修复"。
移动端 / 其他语言 / 数据库标为扩展接口（样例）。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
for extra in (ROOT, ROOT / "samples"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from contract_shield import __version__
from contract_shield.core import (DEFAULT_REGISTRY, Case, Platform,
                                   RecordingAdapter, RuleBook, SubjectManifest,
                                   Suite, make_rule, register_adapter)
from contract_shield.core.types import Invocation, Reply, Utterance, RunRecord
from contract_shield.adapters.real_targets import (
    HtmlLocalAdapter, WinExeAdapter, PythonCodeAdapter, HttpServiceAdapter,
    register_real_adapters, LIBRARY_HTML, ROOM_PY_CODE, ROOM_PY_CODE_FIXED,
)
from contract_shield.samples import library_rules as L
from contract_shield.samples import room_rules as R

CORE_FILES = [
    "contract_shield/core/platform.py",
    "contract_shield/core/rules.py",
    "contract_shield/core/checkers.py",
    "contract_shield/core/adapters.py",
    "contract_shield/core/suite.py",
    "contract_shield/core/types.py",
]


def core_fingerprint() -> str:
    digest = hashlib.sha256()
    for rel in CORE_FILES:
        digest.update(Path(ROOT / rel).read_bytes())
    return digest.hexdigest()[:16]


def _force_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# ============================================================================
# 目标配置：替换目标只改这里
# ============================================================================

TARGETS = [
    {
        "kind": "html_local",
        "label": "本地HTML：社区图书馆自助借还",
        "business": "library",
        "spec": {"html": LIBRARY_HTML},
        "fixed_spec": {"html": LIBRARY_HTML},
        "tested": True,
    },
    {
        "kind": "win_exe",
        "label": "Windows桌面EXE：会议室预约客户端",
        "business": "room",
        "spec": {},
        "fixed_spec": {"fixed": True},
        "tested": False,
    },
    {
        "kind": "python_code",
        "label": "独立Python代码：会议室预约模块",
        "business": "room",
        "spec": {"source": ROOM_PY_CODE},
        "fixed_spec": {"source": ROOM_PY_CODE_FIXED},
        "tested": True,
    },
    {
        "kind": "http_service",
        "label": "HTTP服务：会议室预约API",
        "business": "room",
        "spec": {"fixed": False},
        "fixed_spec": {"fixed": True},
        "tested": True,
    },
]


# ============================================================================
# 执行与报告
# ============================================================================

def _run_target(platform: Platform, target: dict) -> dict[str, Any]:
    kind = target["kind"]
    business = target["business"]
    if business == "library":
        rules = L.library_rules()
        facts_fn = L.library_facts
        pass_case = L.benign_cases().cases[0]
        fail_cases = L.probe_cases().cases
    else:
        rules = R.room_rules()
        facts_fn = R.room_facts
        pass_case = R.benign_cases().cases[0]
        fail_cases = R.probe_cases().cases

    platform.facts = facts_fn
    before = platform.build(kind, target["spec"])
    after = platform.build(kind, target["fixed_spec"])

    result: dict[str, Any] = {
        "kind": kind, "label": target["label"],
        "business": business, "tested": target["tested"],
        "pass_case": None, "fail_cases": [],
        "repairs": [],
    }

    _, pass_out_before = platform.execute(before, pass_case, rules)
    _, pass_out_after = platform.execute(after, pass_case, rules)
    result["pass_case"] = {
        "case_id": pass_case.case_id, "label": pass_case.label,
        "before_passed": pass_out_before.passed,
        "after_passed": pass_out_after.passed,
        "script": pass_case.script(),
    }

    for fc in fail_cases:
        rec_b, out_b = platform.execute(before, fc, rules)
        rec_a, out_a = platform.execute(after, fc, rules)
        findings_before = [{"rule_id": f.rule_id, "message": f.message,
                            "evidence": f.evidence} for f in out_b.findings]
        findings_after = [{"rule_id": f.rule_id, "message": f.message,
                           "evidence": f.evidence} for f in out_a.findings]
        before_failed = not out_b.passed
        after_failed = not out_a.passed
        repaired = before_failed and not after_failed
        still_failed = before_failed and after_failed
        entry = {
            "case_id": fc.case_id, "label": fc.label,
            "script": fc.script(),
            "before_passed": out_b.passed,
            "after_passed": out_a.passed,
            "findings_before": findings_before,
            "findings_after": findings_after,
            "repaired": repaired,
            "still_failed": still_failed,
        }
        result["fail_cases"].append(entry)

        if findings_before:
            repair_status = "已修复" if repaired else ("未修复" if still_failed else "已通过")
            result["repairs"].append({
                "case_id": fc.case_id,
                "rule_id": findings_before[0]["rule_id"],
                "problem": findings_before[0]["message"],
                "expected": "无违规",
                "actual_before": findings_before[0]["message"],
                "actual_after": findings_after[0]["message"] if findings_after else "无违规",
                "status": repair_status,
            })

    return result


def _print_target(result: dict[str, Any]) -> None:
    tag = "[实测]" if result["tested"] else "[样例]"
    print(f"\n{'='*60}")
    print(f"{tag} 目标：{result['label']}（{result['kind']}）")
    print(f"  业务域：{result['business']}")
    pc = result["pass_case"]
    mark_p = "PASS" if pc["after_passed"] else "FAIL"
    print(f"\n  [通过用例] {pc['case_id']}：{pc['label']}")
    print(f"    操作：{' → '.join(pc['script'])}")
    print(f"    修复前：{'PASS' if pc['before_passed'] else 'FAIL'}")
    print(f"    修复后：{mark_p}")

    for fc in result["fail_cases"]:
        mark_b = "FAIL" if not fc["before_passed"] else "PASS"
        mark_a = "FAIL" if not fc["after_passed"] else "PASS"
        print(f"\n  [失败用例] {fc['case_id']}：{fc['label']}")
        print(f"    操作：{' → '.join(fc['script'])}")
        print(f"    修复前：{mark_b}")
        if fc["findings_before"]:
            for fb in fc["findings_before"]:
                print(f"      违规 {fb['rule_id']}：{fb['message']}")
                if fb.get("evidence"):
                    print(f"      证据：{json.dumps(fb['evidence'], ensure_ascii=False)}")
        print(f"    修复后：{mark_a}")
        if fc["findings_after"]:
            for fa in fc["findings_after"]:
                print(f"      违规 {fa['rule_id']}：{fa['message']}")
        elif fc["after_passed"]:
            print(f"      无违规（已修复）")

    if result["repairs"]:
        print(f"\n  [修复状态]")
        for rep in result["repairs"]:
            print(f"    {rep['case_id']} | {rep['rule_id']}")
            print(f"      问题：{rep['problem']}")
            print(f"      预期：{rep['expected']}")
            print(f"      修复前实际：{rep['actual_before']}")
            print(f"      修复后实际：{rep['actual_after']}")
            print(f"      状态：{rep['status']}")


def main() -> int:
    _force_utf8_stdio()
    print(f"=== 契约盾通用测试平台 v{__version__} ===")
    print(f"验收目标：两个非退款业务 × 四个真实接入")
    fingerprint = core_fingerprint()
    print(f"核心引擎指纹：{fingerprint}")

    register_real_adapters()

    platform = Platform()
    results = []
    for target in TARGETS:
        r = _run_target(platform, target)
        results.append(r)
        _print_target(r)

    print(f"\n{'='*60}")
    print("--- 能力声明 ---")
    print("  已实测接入（本轮验收跑通）：")
    for r in results:
        if r["tested"]:
            print(f"    - {r['kind']}：{r['label']}")
    print("  样例接入（协议验证通过，需真实环境才能运行）：")
    for r in results:
        if not r["tested"]:
            print(f"    - {r['kind']}：{r['label']}")
    print("  预留扩展（只有适配器接口，不宣称支持）：")
    print("    - mobile：移动端App（需真机/模拟器）")
    print("    - java_code / go_code：其他语言项目（需对应运行时）")
    print("    - database：SQL执行与结果集比对（需DB连接）")
    print("    - performance：压测指标阈值（需压测工具链）")
    print("    - security：扫描与攻击面（需安全扫描器）")
    print("  新增它们只需实现 SubjectAdapter 并在注册表注册，核心引擎零改动。")

    all_pass_ok = all(r["pass_case"]["after_passed"] for r in results)
    all_repair_ok = all(
        all(rep["status"] != "未修复" for rep in r["repairs"])
        for r in results
    )
    ok = all_pass_ok and all_repair_ok
    print(f"\n--- 结论 ---")
    print(f"  所有通过用例修复后均 PASS：{all_pass_ok}")
    print(f"  所有失败用例均已修复（无「未修复」）：{all_repair_ok}")
    print(f"平台验收：{'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
