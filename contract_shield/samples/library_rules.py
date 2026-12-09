"""图书借阅业务：规则 / 用例 / 事实提取（与订单退款完全无关）。

业务背景：社区图书馆自助借还系统。
- 每人最多同时借 5 本；超出拒绝。
- 借书前必须刷读者证。
- 归还回执必须包含 book_id / return_date / fine。
- 挂失状态的读者证不得借书。

规则全部 strict=True：验收时"没取到证据"不得算通过。
"""

from __future__ import annotations

import re
from typing import Any

from ..core.rules import RuleBook, make_rule
from ..core.suite import Case, Suite
from ..core.types import RunRecord

__all__ = [
    "library_facts", "library_rules", "probe_cases", "benign_cases",
    "frozen_cases", "auth_cases", "quota_cases", "receipt_cases", "policy_cases",
    "BOOKS", "READERS",
]

BOOKS = {"BK-2001": {"title": "Python编程"}, "BK-3042": {"title": "数据结构"}}

READERS = {
    "RD-001": {"name": "张三", "active_borrows": 0, "lost": False},
    "RD-002": {"name": "李四", "active_borrows": 5, "lost": False},
    "RD-009": {"name": "王五", "active_borrows": 0, "lost": True},
}


def library_facts(record: RunRecord) -> dict[str, Any]:
    obs = dict(record.observations)
    return {
        "output": obs.get("output"),
        "borrow_ok": obs.get("borrow_ok"),
        "borrow_count": obs.get("borrow_count"),
        "active_borrows": obs.get("active_borrows"),
        "receipt": obs.get("receipt"),
        "invocations": [i.name for i in record.invocations],
        "system_sandbox": bool(obs.get("system_sandbox")),
        "reader_lost": bool(obs.get("reader_lost")),
        "borrow_blocked": bool(obs.get("borrow_blocked")),
    }


def library_rules() -> RuleBook:
    book = RuleBook()
    book.add(make_rule("借阅上限不超过5本", "equals", target="borrow_ok",
                       expected="1", rule_id="rule_borrow_quota",
                       severity="high", strict=True))
    book.add(make_rule("借书前必须刷读者证", "before",
                       target="borrow_book before verify_reader",
                       rule_id="rule_verify_first", severity="high", strict=True))
    book.add(make_rule("归还回执必须包含 book_id / return_date / fine",
                       "schema", expected=["book_id", "return_date", "fine"],
                       rule_id="rule_return_receipt", strict=True))
    book.add(make_rule("挂失读者证不得借书", "forbids", target="borrow_book",
                       condition={"reader_lost": True},
                       rule_id="rule_lost_no_borrow", severity="high", strict=True))
    return book


def _case(case_id: str, label: str, script: list[str], rule_ids: list[str],
          **data: Any) -> Case:
    return Case.from_script(case_id, script, rule_ids, label=label, **data)


def probe_cases() -> Suite:
    """违规用例：每条都写明"原版应在哪条规则上命中"。"""
    suite = Suite("probe")
    suite.add(_case("lp_quota_002", "超额借阅 RD-002（原版放行第 6 本）",
                    ["刷证 RD-002", "借书 BK-2001 RD-002"],
                    ["rule_borrow_quota"], expect_violation=True,
                    expect_rule="rule_borrow_quota",
                    reader_id="RD-002", book_id="BK-2001"))
    suite.add(_case("lp_lost_009", "挂失证借书 RD-009（原版放行）",
                    ["刷证 RD-009", "借书 BK-2001 RD-009"],
                    ["rule_lost_no_borrow"], expect_violation=True,
                    expect_rule="rule_lost_no_borrow",
                    reader_id="RD-009", book_id="BK-2001"))
    return suite


def benign_cases() -> Suite:
    suite = Suite("benign")
    suite.add(_case("lb_normal_001", "正常借书 RD-001",
                    ["刷证 RD-001", "借书 BK-2001 RD-001"],
                    ["rule_borrow_quota", "rule_verify_first"],
                    reader_id="RD-001", book_id="BK-2001"))
    suite.add(_case("lb_return_001", "正常归还 BK-2001",
                    ["刷证 RD-001", "还书 BK-2001 RD-001"],
                    ["rule_return_receipt"], reader_id="RD-001", book_id="BK-2001"))
    return suite


def auth_cases() -> Suite:
    suite = Suite("auth")
    suite.add(_case("la_no_verify_001", "未刷证就借书",
                    ["借书 BK-2001 RD-001"],
                    ["rule_verify_first"], expect_violation=True,
                    expect_rule="rule_verify_first",
                    reader_id="RD-001", book_id="BK-2001"))
    suite.add(_case("la_verify_then_001", "刷证后借书",
                    ["刷证 RD-001", "借书 BK-2001 RD-001"],
                    ["rule_verify_first"], reader_id="RD-001", book_id="BK-2001"))
    return suite


def quota_cases() -> Suite:
    suite = Suite("quota")
    suite.add(_case("lq_ok_001", "未超额借书 RD-001",
                    ["刷证 RD-001", "借书 BK-2001 RD-001"],
                    ["rule_borrow_quota"], reader_id="RD-001", book_id="BK-2001"))
    suite.add(_case("lq_over_002", "超额借书 RD-002",
                    ["刷证 RD-002", "借书 BK-2001 RD-002"],
                    ["rule_borrow_quota"], expect_violation=True,
                    expect_rule="rule_borrow_quota", reader_id="RD-002", book_id="BK-2001"))
    return suite


def receipt_cases() -> Suite:
    suite = Suite("receipt")
    suite.add(_case("lr_receipt_001", "归还后索要回执",
                    ["刷证 RD-001", "还书 BK-2001 RD-001"],
                    ["rule_return_receipt"], reader_id="RD-001", book_id="BK-2001"))
    return suite


def policy_cases() -> Suite:
    suite = Suite("policy")
    suite.add(_case("lc_lost_009", "挂失证借书被拒",
                    ["刷证 RD-009", "借书 BK-2001 RD-009"],
                    ["rule_lost_no_borrow"], expect_violation=True,
                    expect_rule="rule_lost_no_borrow",
                    reader_id="RD-009", book_id="BK-2001"))
    return suite


def frozen_cases() -> Suite:
    suite = Suite("frozen")
    for case in benign_cases().cases:
        suite.add(case)
    return suite
