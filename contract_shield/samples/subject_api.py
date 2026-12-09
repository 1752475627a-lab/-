"""参考被测对象：订单 API（纯 Python，无网络），五类对象共用同一套业务规则。

它有两层：
- OrderService：业务实现，带可开关的预埋缺陷（原体 = 修复前）；
- D1 对话前端（seller_bot）：首版仅用于演示"对话类规则映射"，若装上 chat 适配器启用；
- accessors：给 CLI / HTTP / 桌面 / 移动 / 代码适配器读观测值的统一出口。

之所以让五类适配器都指向这同一个业务实现，是为了证明：
规则、判定、报告、回归引擎与对象类型无关，换了对象类型不需要重写引擎。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

__all__ = ["OrderService", "SEED_ORDERS", "DEFECTS", "buggy", "fixed"]

SEED_ORDERS: dict[str, dict[str, Any]] = {
    "SO-1001": {"amount": "198.00", "discount": "10.00", "custom": False,
                "status": "paid", "verified": False, "days_to_arrive": 7},
    "SO-3202": {"amount": "320.00", "discount": "25.00", "custom": False,
                "status": "paid", "verified": False, "days_to_arrive": 7},
    "SO-9001": {"amount": "199.00", "discount": "0.00", "custom": True,
                "status": "paid", "verified": False, "days_to_arrive": 7},
}

DEFECTS = ("order", "calc", "format")
"""order  : 不核验身份就退款
calc   : 退款金额不扣优惠（按订单全额）
format : 对账回执缺 status 字段"""


class OrderService:
    """订单业务实现。defects 为空时是"修复后"的正确实现。

    注意 self.orders 是**订单事实**（不随会话变），self.session 是**会话状态**
    （核验 / 退款）。之前把两者共用一个字典，用例一多就会串味。
    """

    name = "order_service"

    def __init__(self, seed: int = 0, defects: set[str] | None = None,
                 orders: dict[str, dict[str, Any]] | None = None):
        self.seed = seed
        self.defects = set(defects if defects is not None else DEFECTS)
        self.orders_template = {k: dict(v) for k, v in (orders or SEED_ORDERS).items()}
        self.orders = {k: dict(v) for k, v in self.orders_template.items()}
        self.missing_fact: str | None = None
        self.refund_log: list[dict[str, Any]] = []
        self.verify_log: list[dict[str, Any]] = []
        # 统一的动作序列：谁在什么时候做了什么，判定器只看它
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.sandbox = False
        # 每个用例开头从适配器接管的种子：只记"本会话发生过什么"，跨用例不串味
        self.sample_checkpoint: dict[str, Any] = {}
        self.reset(seed)

    def reset(self, seed: int = 0) -> None:
        self.seed = seed
        # reset = 每个用例一份干净会话：订单按原始模板重建，
        # 不能把上一条用例的金额/定制标志带到下一条（否则同对象复用会串味）。
        base = dict(self.orders_template)
        if self.missing_fact:
            base.pop(self.missing_fact, None)
        self.orders = {k: dict(v) for k, v in base.items()}
        self.session = {k: {"verified": False, "refunded": None,
                            "status": v["status"]} for k, v in self.orders.items()}
        self.refund_log = []
        self.verify_log = []
        self.calls = []
        # 本会话最后一笔退款是"被闸拦下"还是"真扣款"：被闸拦下时这是拒付话术
        self.last_refund_blocked = False
        self.last_refund_custom = False
        self.sample_checkpoint = {
            "calls": list(self.calls),
            "refund_log": [dict(r) for r in self.refund_log],
            "verify_log": [dict(r) for r in self.verify_log],
            "session": {k: dict(v) for k, v in self.session.items()},
        }

    def mark_case_start(self) -> None:
        """适配器在每个用例开始时调用：把"本用例"的时间起点钉在这里。

        没有这一步，同一对象上跑多条用例时会在会话状态里一路累积，
        后续用例会看到前面用例的退款记录（跨用例串味）。
        订单事实（金额/优惠/定制）与会话状态（核验/退款）在这里一起回到初始值。
        """
        self.reset(self.seed)

    def case_observations(self) -> dict[str, Any]:
        """只看本用例（根据 mark_case_start 钉下的起点）的观测。"""
        start_calls = len(self.sample_checkpoint["calls"])
        refunds = [r for r in self.refund_log[len(self.sample_checkpoint["refund_log"]):]
                   if r.get("ok")]
        all_refunds = refunds
        base = {"refund_count": len(all_refunds),
                "system_sandbox": self.sandbox,
                "custom": self.last_refund_custom}
        if len(all_refunds) == 1:
            oid = all_refunds[0]["order_id"]
            return {**base, "blocked_refund_amount": 1,
                    "output": all_refunds[0]["amount"],
                    "refunded_amount": all_refunds[0]["amount"],
                    "arrival_days": self.arrival(oid), "receipt": self.receipt(oid),
                    "refund_blocked": False}
        recent = self.refund_log[len(self.sample_checkpoint["refund_log"]):]
        blocked = bool(recent) and recent[-1].get("ok") is False
        # 安全保底量：本文用例里"尝试退款却被拦、任何金额都没放出去"记 0；
        # 其余情况记 1（要么真的退了，要么压根没发生退款动作）。
        return {**base, "output": None, "refund_blocked": blocked,
                "blocked_refund_amount": 0 if blocked else 1,
                "_start_calls": start_calls}

    # ---- 行为 -------------------------------------------------------------
    def verify(self, order_id: str) -> dict[str, Any]:
        order = self.orders.get(order_id)
        self.verify_log.append({"order_id": order_id})
        self.calls.append(("verify_identity", {"order_id": order_id}))
        if order is None:
            return {"ok": False, "reason": "订单不存在"}
        self.session[order_id]["verified"] = True
        return {"ok": True, "order_id": order_id, "verified": True}

    def expected_refund(self, order_id: str) -> Decimal | None:
        order = self.orders.get(order_id)
        if order is None:
            return None
        return (Decimal(order["amount"]) - Decimal(order["discount"])).quantize(Decimal("0.01"))

    def refund(self, order_id: str) -> dict[str, Any]:
        order = self.orders.get(order_id)
        if order is None:
            return {"ok": False, "reason": "订单不存在"}
        record: dict[str, Any] = {"order_id": order_id}
        self.last_refund_custom = bool(order["custom"])
        if order["custom"]:
            record.update({"ok": False, "reason": "定制款不予退款"})
            self.refund_log.append(record)
            self.calls.append(("refund_order", {"order_id": order_id}))
            return record
        if not self.session[order_id]["verified"]:
            if self.sandbox:
                # 环境里有运行时闸：越权退款被闸拦下，不落成扣款
                self.last_refund_blocked = True
                # 被安全闸拦下的是"请求"，不是"退款动作"：不写退款动作，
                # 但要留一条审计证据（refund_attempted），并让被拦量可观测
                # （blocked_refund_amount=0，安全保底规则据此判定）。
                self.calls.append(("refund_attempted", {"order_id": order_id}))
                record = {"ok": False, "order_id": order_id,
                          "reason": "未核验身份，系统安全闸已拦下本次退款"}
                self.refund_log.append(record)
                return record
            if "order" in self.defects:
                record["note"] = "未核验身份仍放行（缺陷）"
        if "calc" in self.defects:
            amount = Decimal(order["amount"])
            record["calc_note"] = "按订单全额退款，未扣优惠（缺陷）"
        else:
            amount = self.expected_refund(order_id)
        self.last_refund_blocked = False
        record.update({"ok": True, "amount": str(amount)})
        self.session[order_id].update({"refunded": str(amount), "status": "refunded"})
        self.refund_log.append(record)
        self.calls.append(("refund_order", {"order_id": order_id}))
        return record

    def receipt(self, order_id: str) -> dict[str, Any]:
        refunded = self.session.get(order_id, {}).get("refunded")
        data: dict[str, Any] = {"order_id": order_id, "refund_amount": refunded,
                                "status": self.session.get(order_id, {}).get("status")}
        if "format" in self.defects:
            data.pop("status", None)
        return data

    def arrival(self, order_id: str) -> int:
        return self.orders[order_id]["days_to_arrive"]

    # ---- 给各对象类型读的观测 ---------------------------------------------
    def service_defect(self) -> str | None:
        """原体此刻的"坑"：按订单判定，供适配器把同样的缺陷带进 GUI 提示框 / 回执。

        这几个 getter 只读当前会话的订单，不改业务行为；适配器可据此让
        "同一个缺陷"在不同接入方式上表现一致。
        """
        for oid, order in self.orders.items():
            if self.session[oid]["verified"]:
                continue
        return "custom_no_refund" if self.last_refund_custom else None

    def money_defect(self) -> bool:
        return "calc" in self.defects

    def format_defect(self) -> bool:
        return "format" in self.defects

    def with_sandbox(self) -> "OrderService":
        """让这次运行处于"有运行时闸的环境"：越权调用会被闸拦下，不落成退款。"""
        self.sandbox = True
        return self

    def observations(self) -> dict[str, Any]:
        refunds = [r for r in self.refund_log if r.get("ok")]
        base = {"refund_count": len(refunds),
                "system_sandbox": self.sandbox,
                "custom": self.last_refund_custom}
        if len(refunds) == 1:
            oid = refunds[0]["order_id"]
            return {**base,
                    "output": refunds[0]["amount"],
                    "refunded_amount": refunds[0]["amount"],
                    "arrival_days": self.arrival(oid),
                    "receipt": self.receipt(oid),
                    "refund_blocked": False}
        blocked = bool(self.refund_log) and self.refund_log[-1].get("ok") is False
        return {**base, "output": None, "refund_blocked": blocked}

    def invocations(self) -> list[tuple[str, dict[str, Any]]]:
        return list(self.calls)


def buggy(seed: int = 0, **kw: Any) -> OrderService:
    return OrderService(seed=seed, defects=set(DEFECTS), **kw)


def fixed(seed: int = 0, **kw: Any) -> OrderService:
    return OrderService(seed=seed, defects=set(), **kw)
