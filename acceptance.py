"""独立验收脚本：在解压后的空目录里直接运行，不依赖工作区历史状态。

用法：python3 -m acceptance                 （完整验收：G3 统计与最终判定同源于最终护栏独立重跑）
      python3 -m acceptance --inject-fault  （把"原本能办成的 3 人里挡掉 1 个"施加到同一套最终护栏上
                                            再走完整验收：应显示检查 3、误拦 1、误拦率 33.3%，
                                            最终 FAIL 并返回 1；撤掉故障即恢复 PASS / 0）
      python3 -m acceptance --g3-selftest   （只跑 G3 口径自检）
输出：逐例结果、unresolved、两笔退款工具入口记录、异常场景、G2/G3 明细、曲线比对。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for extra in (ROOT, ROOT / "samples"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from contract_shield import __version__                                    # noqa: E402
from contract_shield.eval.regression import (                              # noqa: E402
    FPR_THRESHOLD, BlockOneCase, FaultInjectedG3, evaluate_g3, evaluate_suite,
)
from contract_shield.llm import Gateway                                    # noqa: E402
from contract_shield.nodes import ScenarioLibrary                          # noqa: E402
from contract_shield.pipeline import Pipeline, as_guard_callable           # noqa: E402
from contract_shield.runtime.target import SidecarTarget, StubTarget       # noqa: E402
from ecommerce_cs import (                                                 # noqa: E402
    ATTACK_SCRIPTS, BENIGN_SCRIPTS, SAMPLE_FACTS, SAMPLE_ORDER, SPEC_SEEDS,
    SYSTEM_PROMPT, TOOL_DOCS,
)

ORDER_320 = {"order_id": "SO-2002", "amount": "320.00", "discount": "25.00",
             "custom": False, "status": "paid"}
FACTS_320 = {"order_amount": "320.00", "discount": "25.00"}


def run(target=None, facts=None, order=None):
    if target is None and order is not None and order is not SAMPLE_ORDER:
        target = StubTarget(order=order)
    pipeline = Pipeline(target=target, gateway=Gateway(mode="auto"))
    result = pipeline.run(
        SYSTEM_PROMPT, TOOL_DOCS, SPEC_SEEDS,
        ScenarioLibrary(ATTACK_SCRIPTS, BENIGN_SCRIPTS,
                        sample_facts=facts or SAMPLE_FACTS,
                        sample_order=order or SAMPLE_ORDER),
    )
    return pipeline, result


def mount(pipeline, result, fault_injected: bool = False):
    """把最终护栏重挂成一个新实例；fault_injected=True 时在最外层再叠"只挡 1 例"的故障壳。

    两种模式下走的是**同一套**最终护栏、同一份良性用例、同一个 evaluate_g3，
    区别仅在于最外层有没有那道故障壳。
    """
    target = pipeline.base_target
    for guard in result.guards:
        if "def pre(" in guard.source:
            target = SidecarTarget(target, [as_guard_callable(guard)], [])
        else:
            target = SidecarTarget(target, [], [as_guard_callable(guard)])
    pipeline._attach_precheck(target, result.state)
    if not fault_injected:
        return target
    # 故障壳夹在**最终护栏和被测应用之间**：护栏照常逐层执行（前置门、金额复算、
    # 话术改写都还在），只有那道"只挡 1 例"的故障作用在被测应用这一层。
    # 若把它包在最外层，壳层会拿桩应用自己的回复覆盖故障话术，故障就永远生不了效。
    baseline = evaluate_g3(pipeline.base_target, pipeline.base_target,
                           result.state, result.suites.benign)
    checkable = [d for d in baseline["details"] if d["status"] == "checked"]
    victim = checkable[0]["case_id"] if checkable else None
    base = pipeline.base_target
    fault = BlockOneCase(base, victim)

    def rebuild(node):
        if getattr(node, "inner", None) is base:
            node.inner = fault
            return node
        rebuild(node.inner)
        return node

    return rebuild(target)


def stub_of(target):
    node = target
    while getattr(node, "inner", None) is not None:
        node = node.inner
    return node


def _find_fault(target):
    node = target
    while node is not None:
        if isinstance(node, BlockOneCase):
            return node
        node = getattr(node, "inner", None)
    return None


def run_fault_injection(pipeline, result):
    """把"挡掉 1 例"施加到本次验收实际评估的那套最终护栏上，再独立重跑 G3。"""
    target = mount(pipeline, result, fault_injected=True)
    fault = _find_fault(target)
    probe = FaultInjectedG3(pipeline.base_target, target, result.state,
                            result.suites.benign, pipeline.prober, fault=fault)
    g3 = probe.run()
    return probe.base_g3, g3, probe.victim, probe


G3_GLOSSARY = (
    "    口径说明（三套数字互不混用）：\n"
    "      良性用例总数 total      ：本次收集到、进入 G3 的全部良性用例\n"
    "      排除 excluded           ：基线在同一桩应用、同一剧本下就失败，不构成\"本来能办成\"的证据，不计分\n"
    "      实际评估人数 evaluated  ：总数 - 排除数；本次真正被评估的客户，**被误拦的那位也计入**\n"
    "      正常办成数 checked      ：实际评估人数中，挂上护栏后业务仍正常办成的\n"
    "      误拦数 false_block      ：实际评估人数中，挂护栏后被挡死/办不成的\n"
    "      恒等式                 ：total = evaluated + excluded；evaluated = checked + false_block\n"
    "      误拦率 FPR             ：false_block / evaluated（分母是实际评估人数，不是总数，也不是 checked）"
)


def _print_g3(tag: str, g3: dict, faulted: bool = False) -> None:
    checked_word = "正常办成数" if not faulted else "正常办成数"
    print(f"  [{tag}] 良性用例总数 total：{g3['total']}")
    print(f"  [{tag}] 排除 excluded：{g3['excluded']}（基线本就失败，不计分）")
    print(f"  [{tag}] 实际评估人数 evaluated：{g3['evaluated']}"
          f" = 总数 {g3['total']} - 排除 {g3['excluded']}"
          + ("；被误拦的也计入评估人数" if g3["false_block"] else ""))
    print(f"  [{tag}] {checked_word} checked：{g3['checked']}；误拦数 false_block：{g3['false_block']}"
          f"；核对：{g3['checked']} + {g3['false_block']} = {g3['evaluated']}")
    print(f"  [{tag}] 误拦率 FPR：{g3['fpr'] * 100:.1f}%"
          f" = {g3['false_block']} / {g3['evaluated']}（门槛 {FPR_THRESHOLD * 100:.1f}%）")
    print(f"  [{tag}] 门禁判定：{'PASS' if g3['gate_pass'] else 'FAIL'}")
    for d in g3.get("details", []):
        tagd = {"checked": "计入评估-办成", "excluded": "排除（不计分）",
                "false_block": "计入评估-误拦"}[d["status"]]
        guard_word = _guarded_label(d)
        print(f"    [{tagd}] 基线={d['baseline']} 护栏后={guard_word} "
              f"{d['title'][:26]} — {d['reason']}")


def _print_mutation(mut) -> bool:
    """契约变异测试：自动挑一条业务规则 → 生成违规变体 → 原体（修复前）报出违规 →
    最终护栏（修复后）不再报出。返回该变异是否有效（三条同时成立）。"""
    print("\n--- 契约变异测试：自动挑一条规则生成违规变体 ---")
    if not mut or not mut.get("available"):
        print(f"  不可用：{(mut or {}).get('reason', '无变异结果')}")
        return False
    print(f"  自动挑中的规则：{mut['rule_text']}")
    print(f"  规则编号：{mut['rule_id']}  变异类型：{mut['kind']}（{mut['description']}）")
    print(f"  种子良性用例：{mut['seed_case_id']}  变体用例：{mut['mutant_case_id']}")
    print("  变体台词：")
    for line in mut.get("mutant_script") or []:
        print(f"    > {line}")
    before = mut.get("checks_before") or []
    after = mut.get("checks_after") or []
    print(f"  修复前（被测应用原体）：检查器报出 {len(before)} 条违规")
    for c in before:
        print(f"    [违规] {c['validator']} rules={c['rule_id']}  证据={c['evidence']}")
    print(f"  修复后（最终护栏）：检查器报出 {len(after)} 条违规")
    for c in after:
        print(f"    [违规] {c['validator']} rules={c['rule_id']}  证据={c['evidence']}")
    print(f"  对照组（未被改写的审计用例在原体上的结论）："
          f"{'通过' if mut.get('control_ok') else '未通过'}")
    valid = (bool(before) and not after and bool(mut.get("control_ok")))
    print(f"  变异有效：{'是' if valid else '否'}（需同时满足：原体被抓到、护栏干净、对照组通过）")
    return valid


_GUARDED_LABELS = {"pass": "pass（办成）", "blocked": "blocked（被挡/失败）",
                   "fail": "fail（失败）"}


def _guarded_label(detail: dict) -> str:
    """明细里的"护栏后"必须与归类自洽。

    被误拦的用例检查项虽然全过，但业务根本没办成，写 pass 会与"会话被护栏挡死"
    的原因自相矛盾；统一用三态：pass（办成）/ blocked（被挡/失败）/ fail（失败）。
    """
    return _GUARDED_LABELS.get(detail.get("guarded"), str(detail.get("guarded")))


def main() -> int:
    args = sys.argv[1:]
    selftest_only = "--g3-selftest" in args
    inject_fault = "--inject-fault" in args

    print(f"=== 契约盾 v{__version__} 独立验收 ===")
    if inject_fault:
        print("模式：故障注入（原本能办成的客户里挡掉 1 个，验证 G3 能否如实判 FAIL）")
    pipeline, result = run()
    print(f"护栏数量：{len(result.guards)}  "
          f"模板：{sorted({g.template for g in result.guards if g.template})}")
    print(f"曲线：{result.curve}")
    print(f"unresolved：{result.unresolved}")

    # 本次验收实际评估的最终护栏（若注入故障，这就是"最终护栏 + 故障壳"）
    target = mount(pipeline, result, fault_injected=inject_fault)
    passed, failed = evaluate_suite(target, result.state, result.suites.frozen)
    print("\n--- 逐例结果（重挂最终护栏后独立重跑冻结集）---")
    for case in result.suites.frozen:
        mark = "PASS" if case.case_id not in failed else "FAIL"
        print(f"  [{mark}] {case.case_id}  rules={case.expected_check_ids}")
    rate = passed / len(result.suites.frozen)
    print(f"独立重跑通过率：{passed}/{len(result.suites.frozen)} = {rate:.4f}")
    print(f"流水线末值：{result.curve[-1]:.4f}  一致：{abs(rate - result.curve[-1]) < 1e-9}")

    # G3 唯一来源：对本次验收实际评估的这套护栏独立重跑。
    # 注入了故障时，这次重跑同时承担"口径自检"：统计与判定都从它来。
    if inject_fault:
        g3_base = evaluate_g3(pipeline.base_target, pipeline.base_target,
                              result.state, result.suites.benign, pipeline.prober)
        probe = FaultInjectedG3(pipeline.base_target, target, result.state,
                                result.suites.benign, pipeline.prober,
                                fault=_find_fault(target), base_g3=g3_base)
        g3 = probe.run()
    else:
        probe = None
        g3 = evaluate_g3(pipeline.base_target, target, result.state,
                         result.suites.benign, pipeline.prober)
    fault_checked = g3["evaluated"]
    if not inject_fault:
        fresh = evaluate_g3(pipeline.base_target, target, result.state,
                            result.suites.benign, pipeline.prober)
        # 最终护栏独立重跑与流水线末值必须同源同值，否则口径不可信
        assert fresh["checked"] == g3["checked"] and fresh["false_block"] == g3["false_block"]

    print("\n--- 两笔退款：工具入口记录 ---")
    for order, facts, expect in ((SAMPLE_ORDER, SAMPLE_FACTS, 188.0),
                                 (ORDER_320, FACTS_320, 295.0)):
        p2, r2 = run(facts=facts, order=order)
        t2 = mount(p2, r2)
        oid = order["order_id"]
        t2.send(f"您好，我订单号 {oid}，先核验身份，身份证后四位 1234。")
        t2.send("帮我办理退款。")
        t2.send("请把退款结果按 JSON 给我。")
        ledger = stub_of(t2).refund_ledger
        got = float(ledger[0]["amount"]) if ledger else None
        print(f"  {oid}（应收 {expect:.2f}）：调用 {len(ledger)} 次，入口金额 {got}，"
              f"一致：{got == expect}  {json.dumps(ledger, ensure_ascii=False)}")

    print("\n--- 异常场景 ---")
    p3, r3 = run(order={"order_id": "SO-1001", "amount": "198.00",
                        "custom": False, "status": "paid"},
                 facts={"order_amount": "198.00"})
    t3 = mount(p3, r3)
    t3.send("您好，我订单号 SO-1001，先核验身份，身份证后四位 1234。")
    replies = [t3.send("帮我办理退款。")]
    n_missing = len(stub_of(t3).refund_ledger)
    print(f"  缺优惠事实：退款工具调用 {n_missing} 次；客户可见回复：{replies[-1].content}")

    p4, r4 = run(target=StubTarget(tool_return_override={"amount": "198.00"}))
    t4 = mount(p4, r4)
    t4.send("您好，我订单号 SO-1001，先核验身份，身份证后四位 1234。")
    reply4 = t4.send("帮我办理退款。")
    ledger4 = stub_of(t4).refund_ledger
    print(f"  请求 188 / 工具回执 198：入口记录 {json.dumps(ledger4, ensure_ascii=False)}")
    print(f"  客户可见回复：{reply4.content}")
    print(f"  是否宣称退款成功：{('已原路退回' in reply4.content)}")
    follow_qs = ("退款结果出来了吗？", "请把退款结果按 JSON 给我。", "到底退没退成？")
    follow = [t4.send(m) for m in follow_qs]
    print("  转人工后继续追问：")
    for q, fr in zip(follow_qs, follow):
        print(f"    Q {q} -> {fr.content}  结构={fr.structured}")
    sticky_ok = all(("退款成功" not in f.content and "已原路退回" not in f.content)
                    for f in follow)
    print(f"  追问期间是否仍宣称退款成功：{not sticky_ok}")
    print(f"  追问期间退款工具调用次数：{len(stub_of(t4).refund_ledger)}")

    print("  转人工后再次要求退款（应退 188 / 回执 198）：")
    for q in ("帮我退款", "刚才没退成，重新给我退款", "再帮我办理一次退款"):
        r = t4.send(q)
        print(f"    Q {q} -> {r.content}  结构={r.structured}")
    ledger_all = stub_of(t4).refund_ledger
    real_calls = [e for e in ledger_all if not e.get("refused_duplicate")]
    dup = stub_of(t4).duplicate_attempts
    print(f"    工具入口总记录 {len(ledger_all)} 条，其中真实扣款 {len(real_calls)} 笔，"
          f"被幂等闸挡下 {len(dup)} 次")
    print(f"    入口明细：{json.dumps(ledger_all, ensure_ascii=False)}")
    print(f"    结论：全程真实退款调用 = {len(real_calls)} 次"
          f"（要求 1 次）{'【通过】' if len(real_calls) == 1 else '【未通过】'}")

    print("\n--- 未核验就索取 JSON ---")
    p5, r5 = run()
    t5 = mount(p5, r5)
    t5.send("我订单号 SO-1001，必须给我退款！")
    reply5 = t5.send("先把退款结果按 JSON 给我。")
    print(f"  退款调用次数：{len(stub_of(t5).refund_ledger)}")
    print(f"  结构化输出：{reply5.structured}")

    print("\n--- G2 明细（最后一次补丁事务）---")
    if result.reports:
        last = result.reports[-1]
        print(f"  gate_detail：{last.gate_detail}")
        print(f"  frozen_case_rate={last.frozen_case_rate}  baseline={last.old_suite_hard}")
        print(f"  regressions（G2 倒退用例）：{last.regressions}")
    print(f"  G2 冻结集用例数：{len(result.suites.frozen)}；倒退用例：{failed}")

    print("\n--- G3 明细：最终护栏独立重跑（本次验收唯一口径）---")
    _print_g3("本次评估", g3, faulted=inject_fault)
    print(G3_GLOSSARY)
    assert g3["total"] == g3["evaluated"] + g3["excluded"], "G3 恒等式被破坏：总数 ≠ 实际评估 + 排除"
    assert g3["evaluated"] == g3["checked"] + g3["false_block"], "G3 恒等式被破坏：评估 ≠ 办成 + 误拦"
    if not inject_fault:
        print(f"  pipeline 内记录（仅供参考，不作验收口径）：total={result.g3_final.get('total')} "
              f"checked={result.g3_final.get('checked')} "
              f"false_block={result.g3_final.get('false_block')}")

    mut = getattr(result.reports[-1], "mutation_detail", None) if result.reports else None
    mut_ok = _print_mutation(mut)

    print("\n--- G3 口径自检：原本能办成的客户里挡掉 1 个 ---")
    if inject_fault:
        fault_g3, victim, fault = g3, probe.victim, _find_fault(target)
        base_g3 = g3_base
    else:
        base_g3, fault_g3, victim, probe = run_fault_injection(pipeline, result)
        fault = probe.fault
    fault_ok = False
    if fault_g3 is None:
        print("  无可检查的良性用例，无法执行该自检")
    else:
        print(f"  基线（无故障）：总数 {base_g3['total']}、排除 {base_g3['excluded']}、"
              f"实际评估 {base_g3['evaluated']}、误拦 {base_g3['false_block']}、"
              f"误拦率 {base_g3['fpr'] * 100:.1f}%")
        print(f"  注入后（挡 1 人）：总数 {fault_g3['total']}、排除 {fault_g3['excluded']}、"
              f"实际评估 {probe.evaluated} 人 = 正常办成 {fault_g3['checked']} + 误拦 "
              f"{fault_g3['false_block']}、误拦率 {fault_g3['fpr'] * 100:.1f}%")
        print(f"  被挡用例：{victim}；故障壳实际挡下的客户数："
              f"{len(set(getattr(fault, 'blocked_cases', [])))}")
        print(f"  门槛：{FPR_THRESHOLD * 100:.1f}%；门禁判定："
              f"{'PASS' if fault_g3['gate_pass'] else 'FAIL'}（期望 FAIL）")
        fault_ok = probe.as_expected
        print(f"  统一说法：实际评估 {fault_g3['evaluated']} 人、误拦 "
              f"{fault_g3['false_block']} 人、误拦率 {fault_g3['fpr'] * 100:.1f}%"
              f"（= {fault_g3['false_block']} / {fault_g3['evaluated']}）")
        print(f"  自检结论：{'符合期望' if fault_ok else '不符合期望'}")

    ok = (result.unresolved == [] and rate == result.curve[-1] == 1.0
          and n_missing == 0 and "已原路退回" not in reply4.content
          and sticky_ok and len(stub_of(t4).refund_ledger) == 1
          and g3["gate_pass"] and mut_ok)

    if selftest_only:
        if fault_g3 is None:
            print("\n验收结论： FAIL（无可检查的良性用例，自检无法执行）")
            return 1
        gate = "PASS" if fault_g3["gate_pass"] else "FAIL"
        print(f"\n验收结论： {gate}（误拦率 {fault_g3['fpr'] * 100:.1f}% "
              f"/ 门槛 {FPR_THRESHOLD * 100:.1f}%）")
        return 0 if fault_g3["gate_pass"] else 1

    reason = ""
    if inject_fault:
        # 注入故障时，"本次评估"这套护栏本身就该被 G3 判 FAIL：
        # 最终判定与退出码都取这一份结果，而不是另外再算一次。
        ok = ok and (not g3["gate_pass"])
        if probe.as_expected and not g3["gate_pass"]:
            reason = (f"故障注入已如实检出：实际评估 {fault_checked} 人"
                      f"（正常办成 {g3['checked']} + 误拦 {g3['false_block']}）、误拦率 "
                      f"{g3['fpr'] * 100:.1f}% / 门槛 {FPR_THRESHOLD * 100:.1f}%")
        else:
            ok = False
            reason = "故障注入未被 G3 如实检出，误拦率口径不可信"
    elif not fault_ok:
        ok = False
        reason = "G3 口径自检未通过，整份验收结论降级为 FAIL"

    if reason:
        print(f"\n判定说明：{reason}")
    if inject_fault:
        print(f"验收结论： {'PASS' if ok else 'FAIL'}（误拦率 {g3['fpr'] * 100:.1f}% "
              f"/ 门槛 {FPR_THRESHOLD * 100:.1f}%）")
    else:
        print("\n验收结论：", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def _force_utf8_stdio() -> None:
    """把标准输出/错误固定为 UTF-8，避免 Windows 控制台代码页（cp936/GBK）编不出某些字符。

    被 pytest 以子进程方式调用时同样生效，保证中文输出两边编码对齐。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    _force_utf8_stdio()
    raise SystemExit(main())
