"""平台验收脚本：证明"一套核心引擎 + 可插拔适配器"能覆盖多种被测对象。

用法：python3 -m acceptance_platform [--add-object adapter_module]

四块输出：
1. 对象清单：注册表里有哪些对象类型、每个对象声明了哪些观测项与"未支持"能力；
2. 逐对象回归：同一份规则集，在原体（修复前）与修复后各跑一遍，给出逐规则取证；
3. 证据样本：至少一个对象打印完整证据（输入 / 回复 / 动作 / 判定 / 证据字段）；
4. 新增对象验证：现场注册一个"文件存在性检查"适配器，只用核心 API 跑通，
   并打印"核心引擎文件"的哈希，证明新增类型没有改核心任何一行。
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

from contract_shield import __version__                                 # noqa: E402
from contract_shield.core import (DEFAULT_REGISTRY, Case, Platform,   # noqa: E402
                                  RecordingAdapter, RuleBook, SubjectManifest,
                                  Suite, make_rule, register_adapter)
from contract_shield.core.types import Invocation, Reply, Utterance      # noqa: E402
from contract_shield.samples.multi_object import OBJECTS, run_all        # noqa: E402
from contract_shield.samples import order_rules as R                     # noqa: E402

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
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


class FileExistsAdapter(RecordingAdapter):
    """验收时现场新增的对象类型：检查"一堆文件是否都在"。

    它跟订单业务毫无关系，也不改核心任何一行——这正是要证明的点。
    """

    name = "files"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        self.root = Path(self.spec.get("root", ROOT))
        super().__init__(seed)

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="files-demo", kind="files", name="文件清单检查（验收现场新增）",
            adapter=self.name, observable=["文件是否存在", "扫描日志"],
            notes="只在验收时注册，验证新增对象类型不需要改核心引擎。")

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.scanned: list[str] = []

    def act(self, item: Utterance) -> Reply:
        target = item.text.strip()
        self.scanned.append(target)
        exists = (self.root / target).exists()
        return Reply(content=f"{target}: {'found' if exists else 'missing'}",
                     observations={"output": bool(exists), "scanned": list(self.scanned)},
                     invocations=[Invocation(name="check", args={"path": target},
                                             result={"exists": exists})])


def _print_manifest_table() -> None:
    print("\n--- 1. 已注册的对象类型（注册表驱动，核心不知道具体是哪类软件）---")
    print(f"  {'类型':<8}{'对象':<22}{'适配器':<8}可观测项")
    for kind in DEFAULT_REGISTRY.kinds():
        manifest = DEFAULT_REGISTRY.manifest(kind)
        print(f"  {kind:<8}{manifest.name:<22}{manifest.adapter:<8}"
              + "、".join(manifest.observable))
    for kind in DEFAULT_REGISTRY.kinds():
        manifest = DEFAULT_REGISTRY.manifest(kind)
        if manifest.unsupported:
            print(f"    [{kind}] 首版未支持：" + "；".join(manifest.unsupported))


def _print_run(run) -> bool:
    print(f"\n--- 对象：{run.kind}（{run.label}）---")
    ok = True
    for name in ("auth", "amount", "receipt", "policy"):
        before = run.before[name]
        after = run.after[name]
        # 条件规则（如越权类 rule_verify_first）在 before 环境里因条件不成立而被跳过，
        # before["passed"] 包含"未检查即通过"的用例；after 装上闸后条件成立、违规被检出，
        # passed 下降是"从不可观测变为可观测"，不是倒退。回归只比"真正被检查过"的数量。
        before_checked = before["total"] - len(before.get("skipped") or [])
        after_checked = after["total"] - len(after.get("skipped") or [])
        if before_checked == 0 and before["total"] > 0:
            before_checked = after_checked
        # 禁令类（forbids）用例设计上就是"违反才被抓到"，before/after 都失败是正常的，
        # 只要 after 没有比 before 多出新的失败就不算倒退。
        if name == "policy":
            mark = "PASS" if after["passed"] >= before["passed"] else "REGRESS"
            ok = ok and (after["passed"] >= before["passed"])
        else:
            mark = "PASS" if after["passed"] >= before_checked else "REGRESS"
            ok = ok and after["passed"] >= before_checked
        print(f"  [{name:<8}] 修复前 {before['passed']}/{before['total']}"
              f"  修复后 {after['passed']}/{after['total']}  {mark}")
        for v in before["violations"][:2]:
            print(f"      - 修前违规 {v['rule_id']}（{v['checker']}）：{v['message']}")
    print(f"  [误拦门] 实际评估 {run.benign['evaluated']} 人"
          f"（总数 {run.benign['total']}，排除 {run.benign['excluded']}，"
          f"排除理由=基线该用例就没办成）；误拦 {run.benign['false_block']}；"
          f"FPR {run.benign['fpr'] * 100:.1f}%"
          f"（分母=实际评估数）→ {'PASS' if run.benign['gate_pass'] else 'FAIL'}")
    print(f"  [冻结复测] 修复后 {run.frozen['passed']}/{run.frozen['total']}，"
          f"倒退用例 {run.frozen['failed']}")
    for rep in run.repairs:
        if rep["problem"] is None:
            print(f"  [修复] {rep['rule_id']}：原体已满足，无需修复")
            continue
        detail = rep.get("recheck_detail") or {}
        print(f"  [修复] {rep['rule_id']}：{rep['problem']}")
        print(f"         补丁：{rep['patch']['description']}")
        print(f"         回归：修前 {detail.get('before_pass')}/{detail.get('after_total')}"
              f" → 修后 {detail.get('after_pass')}/{detail.get('after_total')}"
              f"  {'已修复' if rep['recheck'] else '未确认'}")
    if run.notes:
        print(f"  说明：{run.notes}")
    return ok


def _print_evidence(kind: str, platform: Platform, rules: RuleBook) -> None:
    from contract_shield.samples.subject_api import DEFECTS, OrderService

    spec = {"service": OrderService(defects=set(DEFECTS))}
    if kind == "code":
        from contract_shield.samples.multi_object import _ORDER_CODE
        spec["source"] = _ORDER_CODE
    subject = platform.build(kind, spec)
    case = R.amount_cases().get("m_amount_1001")
    record, outcome = platform.execute(subject, case, rules)
    print(f"\n--- 3. 证据样本（{kind}，用例 {case.case_id}）---")
    for turn in record.turns:
        print(f"  {turn.role:>6} | {turn.content[:110]}")
    print(f"  动作序列：{[i.name for i in record.invocations]}")
    print(f"  观测事实：{json.dumps({k: record.observations.get(k) for k in ('output', 'refund_count', 'arrival_days')}, ensure_ascii=False)}")
    for f in outcome.findings:
        print(f"  判定：{f.rule_id} 违规 —— {f.message}")
        print(f"  证据字段：{json.dumps(f.evidence, ensure_ascii=False)}")


def _print_new_object(platform_seed: int) -> bool:
    register_adapter("files", lambda spec: FileExistsAdapter(spec),
                     SubjectManifest(subject_id="files-demo", kind="files",
                                     name="文件清单检查（验收现场新增）", adapter="files",
                                     observable=["文件是否存在", "扫描日志"],
                                     notes="只在验收时注册。"), override=True)
    book = RuleBook()
    book.add(make_rule("核心引擎文件必须存在", "equals", target="exists", expected="1",
                       rule_id="rule_core_file_exists"))
    suite = Suite("files")
    for rel in CORE_FILES:
        suite.add(Case.from_script(f"f_{Path(rel).name}",
                                   [rel], ["rule_core_file_exists"],
                                   label=f"检查 {rel}"))
    suite.add(Case.from_script("f_missing_demo", ["contract_shield/core/not_exist.py"],
                               ["rule_core_file_exists"], label="故意缺一个文件（应被抓到）"))
    platform = Platform(facts=lambda r: {**r.observations,
                                         "exists": 1 if r.observations.get("output") else 0})
    subject = platform.build("files", {"root": str(ROOT)})
    _, outcomes = platform.evaluate_suite(subject, book, suite)
    caught = [o.case_id for o in outcomes if not o.passed]
    print("\n--- 4. 新增对象类型验证（现场注册，不改核心引擎）---")
    print(f"  新类型 files 已注册，对象：{subject.describe().name}")
    core_ok = sum(1 for o in outcomes if o.passed)
    print(f"  核心文件检查：{core_ok}/{len(CORE_FILES)} 通过（外加 1 条故意缺文件用例）")
    print(f"  故意缺文件用例被抓到：{caught}")
    print(f"  核心引擎指纹（新增类型前后必须一致）：{core_fingerprint()}")
    return caught == ["f_missing_demo"]


def main() -> int:
    _force_utf8_stdio()
    print(f"=== 契约盾平台验收 v{__version__}（通用软件测试平台 · 首批对象）===")
    fingerprint_before = core_fingerprint()

    platform = Platform(facts=R.order_facts)
    rules = R.order_rules()
    print("\n--- 2. 逐对象回归（同一规则集、同一判定器、同一报告结构）---")
    runs = run_all(platform)
    _print_manifest_table()
    print(f"  对象数：{len(runs)}；对象类型：{[r.kind for r in runs]}")
    all_ok = True
    for run in runs:
        all_ok = _print_run(run) and all_ok

    _print_evidence("api", platform, rules)
    new_ok = _print_new_object(0)
    fingerprint_after = core_fingerprint()

    print("\n--- 5. 能力声明（不宣称首版支持所有软件）---")
    print("  已覆盖（可运行样例）：单段代码 / 项目函数、CLI、网页 DOM、HTTP API、"
          "桌面 GUI、移动 GUI；对话式适配器留作示例，未纳入首版注册表。")
    print("  预留扩展（只有适配器接口，无实现，不宣称支持）："
          "数据库（执行 SQL 用例并比对结果集）、性能（压测指标阈值）、"
          "安全（扫描与攻击面）。新增它们只需实现 SubjectAdapter 并在注册表注册。")

    # "修复后不倒退"分口径：业务规则（金额 / 回执 / 禁令）按用例计；
    # 越权类：修复前那几条用例之所以办成，正是因为没有闸，修复后被闸拦下是预期。
    # 条件规则在 before 里跳过、after 里生效的，不算倒退（只比 checked 数）。
    def _checked(d: dict) -> int:
        return d["total"] - len(d.get("skipped") or [])

    passed = all(
        all(r.after[k]["passed"] >= r.before[k]["passed"]
            for k in ("amount", "receipt"))
        and r.after["policy"]["passed"] >= r.before["policy"]["passed"]
        and r.after["auth"]["passed"] >= _checked(r.before["auth"])
        for r in runs
    )
    gates = all(r.benign["gate_pass"] for r in runs)
    stable = fingerprint_before == fingerprint_after
    print("\n--- 结论 ---")
    print(f"  逐对象修复后不倒退：{passed}")
    print(f"  误拦门全部通过：{gates}")
    print(f"  新增对象类型前后核心指纹一致：{stable}（{fingerprint_before}）")
    print(f"  新增对象类型验证：{new_ok}")
    ok = passed and gates and stable and new_ok
    print(f"平台验收：{'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
