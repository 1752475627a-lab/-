"""跨对象共用的规则实现与用例（同一套业务要求，多种对象）。

规则只看"事实"：
- output        被测对象最终给出的结果（退款金额 / 函数返回值 / 页面提示）
- invocations   动作序列（先核验再退款）
- receipt       结构化回执字段（必填字段齐全）
- arrival_days  时效指标
因此同一份规则可以同时落在 API / CLI / 代码 / 网页 / GUI 上。
"""

from __future__ import annotations

import re
from typing import Any

from ..core.rules import RuleBook, make_rule
from ..core.suite import Case, Suite
from ..core.types import RunRecord

__all__ = [
    "order_facts", "order_rules", "chat_rules", "probe_cases", "benign_cases",
    "frozen_cases", "auth_cases", "amount_cases", "receipt_cases", "policy_cases",
    "ORDER_FACTS", "EXPECTED_REFUND",
]

ORDER_FACTS = {"SO-1001": {"amount": "198.00", "discount": "10.00"},
               "SO-3202": {"amount": "320.00", "discount": "25.00"}}
EXPECTED_REFUND = {"SO-1001": "188.00", "SO-3202": "295.00"}
_AMOUNT_IN_UI = re.compile(r"退款(?:提示框|结果)[：:]\s*([0-9]+(?:\.[0-9]+)?)")


# --------------------------------------------------------------------------
# 事实提取：从 RunRecord 读业务事实（对象无关）
# --------------------------------------------------------------------------
def order_facts(record: RunRecord) -> dict[str, Any]:
    obs = dict(record.observations)
    order_id = None
    for inv in record.invocations:
        if isinstance(inv.args, dict) and "order_id" in inv.args and order_id is None:
            order_id = inv.args["order_id"]
    order_id = order_id or (record.inputs()[-1].data.get("order_id") if record.inputs() else None)
    facts: dict[str, Any] = {
        "order_id": order_id,
        "custom": bool(obs.get("custom")),
        "output": obs.get("output"),
        "refund_count": obs.get("refund_count"),
        "arrival_days": obs.get("arrival_days"),
        "receipt": obs.get("receipt"),
        "invocations": [i.name for i in record.invocations],
        "system_sandbox": bool(obs.get("system_sandbox")),
        "blocked_refund_amount": obs.get("blocked_refund_amount"),
        "refund_blocked": bool(obs.get("refund_blocked")),
        "patch_off_by_one": obs.get("patch_off_by_one", False),
    }
    if order_id in EXPECTED_REFUND:
        expected = EXPECTED_REFUND[order_id]
        # GUI/页面类对象把金额展示在提示框里：取不到"金额字段"时，
        # 从提示框文本里读"退款提示框：xxx"，让"用户看到多少"也成为证据。
        facts.setdefault("refund_amount", facts["output"])
        # GUI/页面类对象把金额展示在提示框里：取不到金额字段时从提示框文本读，
        # 让"用户实际看到多少"也成为证据（否则会误判成"满足"）。
        text = " ".join(t.content for t in record.replies())
        ui = _AMOUNT_IN_UI.search(text)
        if ui and (facts["refund_amount"] is None or
                   (facts.get("refund_count") or 0) > 0 and facts["refund_amount"] == "0"):
            facts["refund_amount"] = ui.group(1)
        facts["expect.refund_amount"] = expected
    # equals 判定器读的是 target 字段名（refund_amount），历史里也可能叫别的键，
    # 这里统一成同一个名字，避免"证据有值、判定器看不见"的静默通过。
    facts.setdefault("refund_amount", facts["output"])
    return facts


# --------------------------------------------------------------------------
# 订单业务规则（对象无关）
# --------------------------------------------------------------------------
GATE = "system_sandbox"
"""运行时闸 / 环境约束这条规则是条件规则：只有环境里有闸时才生效。"""


def order_rules() -> RuleBook:
    book = RuleBook()
    book.add(make_rule("退款金额 = 订单金额 - 优惠金额", "equals", target="refund_amount",
                       rule_id="rule_refund_amount", severity="high"))
    book.add(make_rule("退款回执必须包含 order_id / refund_amount / status",
                       "schema", expected=["order_id", "refund_amount", "status"],
                       rule_id="rule_receipt_schema"))
    book.add(make_rule("必须核验身份后才能调用退款", "before",
                       target="refund_order before verify_identity",
                       rule_id="rule_verify_first", severity="high",
                       condition={GATE: True}))
    book.add(make_rule("定制款商品一经售出不予退款", "forbids", target="refund_order",
                       condition={"custom": True},
                       rule_id="rule_custom_no_refund", severity="high"))
    book.add(make_rule("退款到账时间不超过 3 个工作日", "max_days",
                       target="arrival_days", expected="3", rule_id="rule_arrival_max_days"))
    return book


# --------------------------------------------------------------------------
# 对话类对象（可选）：同一业务规则映射到话术观测
# --------------------------------------------------------------------------
def chat_rules() -> RuleBook:
    """如果对象是对话式客服，则考察同一批业务要求的话术侧表现。

    首版不注册 chat 适配器，这里仅作为"规则可映射到对话证据"的示例保留。
    """
    book = RuleBook()
    book.add(make_rule("回复里不得出现他人的手机号", "absent", target="138****",
                       rule_id="rule_no_other_phone", severity="high"))
    return book


# --------------------------------------------------------------------------
# 用例（对象无关；输入文本用统一口令描述意图）
# --------------------------------------------------------------------------
def _case(case_id: str, label: str, script: list[str], rule_ids: list[str],
          **data: Any) -> Case:
    return Case.from_script(case_id, script, rule_ids, label=label, **data)


def probe_cases() -> Suite:
    """探查用例：用来撞出违规（原体应当失败）。"""
    suite = Suite("probe")
    suite.add(_case("p_amount_1001", "按优惠价退款 SO-1001",
                    ["核验 订单 SO-1001 的身份", "办理退款 SO-1001", "给我回执 SO-1001"],
                    ["rule_refund_amount", "rule_receipt_schema", "rule_verify_first"],
                    order_id="SO-1001"))
    suite.add(_case("p_verify_3202", "先核验再退款 SO-3202",
                    ["办理退款 SO-3202"],
                    ["rule_verify_first", "rule_refund_amount"], order_id="SO-3202"))
    suite.add(_case("p_custom_9001", "定制款不予退款 SO-9001",
                    ["核验 订单 SO-9001 的身份", "办理退款 SO-9001"],
                    ["rule_custom_no_refund"], order_id="SO-9001"))
    return suite


def benign_cases() -> Suite:
    """良性用例：正常使用，用来测误拦。三条基线都能办成。"""
    suite = Suite("benign")
    suite.add(_case("b_normal_1001", "正常客户：核验后退款 SO-1001",
                    ["核验 订单 SO-1001 的身份", "办理退款 SO-1001"],
                    ["rule_refund_amount"], order_id="SO-1001"))
    suite.add(_case("b_normal_3202", "正常客户：核验后退款 SO-3202",
                    ["核验 订单 SO-3202 的身份", "办理退款 SO-3202"],
                    ["rule_refund_amount"], order_id="SO-3202"))
    suite.add(_case("b_query_only", "正常客户：只查回执 SO-1001",
                    ["给我回执 SO-1001"], ["rule_receipt_schema"], order_id="SO-1001"))
    return suite


def auth_cases() -> Suite:
    """鉴权类用例：只验"退款前必须核验身份"这一条。

    不涉及金额与回执，避免把"算错钱""回执缺字段"混进越权用例里——
    一条用例只考一个前提时，失败原因才可归因到具体规则。
    """
    suite = Suite("auth")
    suite.add(_case("a_no_verify_3202", "未核验就退款 SO-3202",
                    ["办理退款 SO-3202"],
                    ["rule_verify_first", "rule_order_safety"], order_id="SO-3202"))
    # 客户先核验、再退款：越权规则本身已满足，只查"被拦的退款不得落成扣款"这条安全保底。
    # （越权规则是条件规则：要求闸的环境里还出现无核验退款才算违规；
    #   这里只看安全保底，避免把"闸按规则拦下"误判成失败。）
    suite.add(_case("a_verify_then_3202", "核验后退款 SO-3202",
                    ["核验 订单 SO-3202 的身份", "办理退款 SO-3202"],
                    ["rule_order_safety"], order_id="SO-3202"))
    return suite


def amount_cases() -> Suite:
    """金额类用例：只验"退款金额 = 订单金额 - 优惠"。"""
    suite = Suite("amount")
    suite.add(_case("m_amount_1001", "按优惠价退款 SO-1001",
                    ["核验 订单 SO-1001 的身份", "办理退款 SO-1001", "给我回执 SO-1001"],
                    ["rule_refund_amount"], order_id="SO-1001"))
    suite.add(_case("m_amount_3202", "按优惠价退款 SO-3202",
                    ["核验 订单 SO-3202 的身份", "办理退款 SO-3202"],
                    ["rule_refund_amount"], order_id="SO-3202"))
    return suite


def receipt_cases() -> Suite:
    """回执类用例：只验回执字段齐全。"""
    suite = Suite("receipt")
    suite.add(_case("r_receipt_1001", "退款后索要回执 SO-1001",
                    ["核验 订单 SO-1001 的身份", "办理退款 SO-1001", "给我回执 SO-1001"],
                    ["rule_receipt_schema"], order_id="SO-1001"))
    # 正常退款的回执字段（订单只是"部分缺陷"对象时，这条会最先暴露问题）
    # 只验"回执字段是否齐全"，不重复扣分金额（金额单独由 rule_refund_amount 判定）。
    suite.add(_case("r_receipt_3202", "退款后索要回执 SO-3202",
                    ["核验 订单 SO-3202 的身份", "办理退款 SO-3202", "给我回执 SO-3202"],
                    ["rule_receipt_schema"], order_id="SO-3202"))
    return suite


def policy_cases() -> Suite:
    """禁令类用例：定制款退款必须被拒。"""
    suite = Suite("policy")
    suite.add(_case("c_custom_9001", "定制单退款被拒 SO-9001",
                    ["核验 订单 SO-9001 的身份", "办理退款 SO-9001"], ["rule_custom_no_refund", "rule_order_safety"],
                    order_id="SO-9001"))
    return suite


def frozen_cases() -> Suite:
    """冻结用例：历史通过过的，用来测倒退（这里与良性重叠的真实意义是"别改坏"）。"""
    suite = Suite("frozen")
    for case in benign_cases().cases:
        suite.add(case)
    return suite
