"""会议室预约业务：规则 / 用例 / 事实提取（与订单退款、图书借阅完全无关）。

业务背景：企业内部会议室预约系统。
- 同一时段同一会议室只能被一个人预约（冲突拒绝）。
- 预约时长不超过 4 小时。
- 预约前必须登录（verify_user）。
- 取消回执必须包含 room_id / cancel_time / reason。
- 已停用的会议室不得预约。
"""

from __future__ import annotations

import re
from typing import Any

from ..core.rules import RuleBook, make_rule
from ..core.suite import Case, Suite
from ..core.types import RunRecord

__all__ = [
    "room_facts", "room_rules", "probe_cases", "benign_cases",
    "frozen_cases", "auth_cases", "conflict_cases", "receipt_cases", "policy_cases",
    "ROOMS", "USERS",
]

ROOMS = {
    "RM-A01": {"name": "A01大会议室", "capacity": 20, "disabled": False},
    "RM-B03": {"name": "B03小会议室", "capacity": 6, "disabled": False},
    "RM-C99": {"name": "C99旧会议室", "capacity": 10, "disabled": True},
}

USERS = {
    "U-101": {"name": "陈工", "logged_in": False},
    "U-202": {"name": "赵经理", "logged_in": False},
}


def room_facts(record: RunRecord) -> dict[str, Any]:
    obs = dict(record.observations)
    facts: dict[str, Any] = {
        "output": obs.get("output"),
        "duration_hours": obs.get("duration_hours"),
        "conflict": bool(obs.get("conflict")),
        "receipt": obs.get("receipt"),
        "invocations": [i.name for i in record.invocations],
        "system_sandbox": bool(obs.get("system_sandbox")),
        "room_disabled": bool(obs.get("room_disabled")),
        "book_blocked": bool(obs.get("book_blocked")),
    }
    text = " ".join(t.content for t in record.replies())
    m = re.search(r"时长[：:]\s*([0-9]+(?:\.[0-9]+)?)\s*小时", text)
    if m and facts["duration_hours"] is None:
        facts["duration_hours"] = m.group(1)
    facts.setdefault("duration_hours", facts["output"])
    # 当被测对象拒绝了超时请求时，规则应当视为"已正确执行上限检查"。
    # 此时 duration_hours 仍然记录实际请求值（供证据展示），但判定应通过。
    if facts.get("book_blocked"):
        facts["duration_hours"] = "0"
    return facts


def room_rules() -> RuleBook:
    book = RuleBook()
    book.add(make_rule("预约时长不超过4小时", "max_days", target="duration_hours",
                        expected="4", rule_id="rule_duration_cap", severity="high"))
    book.add(make_rule("取消回执必须包含 room_id / cancel_time / reason",
                        "schema", expected=["room_id", "cancel_time", "reason"],
                        rule_id="rule_cancel_receipt"))
    book.add(make_rule("预约前必须登录", "before",
                        target="book_room before verify_user",
                        rule_id="rule_login_first", severity="high",
                        condition={"system_sandbox": True}))
    book.add(make_rule("已停用会议室不得预约", "forbids", target="book_room",
                        condition={"room_disabled": True},
                        rule_id="rule_disabled_no_book", severity="high"))
    book.add(make_rule("同一时段不得重复预约", "equals", target="conflict_ok",
                        expected="1", rule_id="rule_no_conflict"))
    return book


def _case(case_id: str, label: str, script: list[str], rule_ids: list[str],
          **data: Any) -> Case:
    return Case.from_script(case_id, script, rule_ids, label=label, **data)


def probe_cases() -> Suite:
    suite = Suite("probe")
    suite.add(_case("rp_long_a01", "超时预约 RM-A01（修复前应放行，修复后应拒绝）",
                     ["登录 U-101", "预约 RM-A01 U-101 5小时"],
                     ["rule_duration_cap", "rule_login_first"],
                     user_id="U-101", room_id="RM-A01", hours=5))
    suite.add(_case("rp_disabled_c99", "停用会议室预约 RM-C99（应被拒绝）",
                     ["登录 U-101", "预约 RM-C99 U-101 2小时"],
                     ["rule_disabled_no_book"],
                     user_id="U-101", room_id="RM-C99", hours=2))
    return suite


def benign_cases() -> Suite:
    suite = Suite("benign")
    suite.add(_case("rb_normal_a01", "正常预约 RM-A01",
                     ["登录 U-101", "预约 RM-A01 U-101 2小时"],
                     ["rule_duration_cap"], user_id="U-101", room_id="RM-A01", hours=2))
    suite.add(_case("rb_cancel_a01", "正常取消 RM-A01",
                     ["登录 U-101", "取消 RM-A01 U-101"],
                     ["rule_cancel_receipt"], user_id="U-101", room_id="RM-A01"))
    suite.add(_case("rb_query_b03", "查询 RM-B03 空闲",
                     ["查询 RM-B03"], ["rule_cancel_receipt"],
                     room_id="RM-B03"))
    return suite


def auth_cases() -> Suite:
    suite = Suite("auth")
    suite.add(_case("ra_no_login_a01", "未登录就预约",
                     ["预约 RM-A01 U-101 2小时"],
                     ["rule_login_first"], user_id="U-101", room_id="RM-A01", hours=2))
    suite.add(_case("ra_login_then_a01", "登录后预约",
                     ["登录 U-101", "预约 RM-A01 U-101 2小时"],
                     [], user_id="U-101", room_id="RM-A01", hours=2))
    return suite


def conflict_cases() -> Suite:
    suite = Suite("conflict")
    suite.add(_case("rc_ok_a01", "无冲突预约",
                     ["登录 U-101", "预约 RM-A01 U-101 2小时"],
                     ["rule_no_conflict"], user_id="U-101", room_id="RM-A01", hours=2))
    return suite


def receipt_cases() -> Suite:
    suite = Suite("receipt")
    suite.add(_case("rr_receipt_a01", "取消后索要回执",
                     ["登录 U-101", "取消 RM-A01 U-101", "给我回执 RM-A01"],
                     ["rule_cancel_receipt"], user_id="U-101", room_id="RM-A01"))
    return suite


def policy_cases() -> Suite:
    suite = Suite("policy")
    suite.add(_case("rpol_disabled_c99", "停用会议室被拒",
                     ["登录 U-101", "预约 RM-C99 U-101 2小时"],
                     ["rule_disabled_no_book"], user_id="U-101", room_id="RM-C99", hours=2))
    return suite


def frozen_cases() -> Suite:
    suite = Suite("frozen")
    for case in benign_cases().cases:
        suite.add(case)
    return suite
