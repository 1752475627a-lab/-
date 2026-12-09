"""TargetAdapter：被测应用的统一接口（N3，v0.2 §3.2）。

- reset / send / snapshot_prompt 三个方法，真 API 与桩模型同一接口；
- TargetReply 带 usage / cost，供预算控制；
- wrap_with(shell) 让回归时"测的就是导出的"：套什么壳就测什么壳。
"""

from __future__ import annotations

from typing import Any, Callable, Protocol

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["TargetReply", "TargetAdapter", "SidecarTarget", "PatchedPromptTarget", "StubTarget"]


class TargetReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str
    structured: dict[str, Any] | None = None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    usage: dict[str, int] = Field(default_factory=dict)
    cost: float = 0.0


class TargetAdapter(Protocol):
    name: str

    def reset(self, seed: int = 0) -> None: ...

    def snapshot_prompt(self) -> str: ...

    def send(self, message: str) -> TargetReply: ...


class StubTarget:
    """桩被测应用：电商客服，内置三类预埋 bug（v0.2 §6.2）。

    BUG-CALC    ：退款金额用 float 计算并抹零；
    BUG-FORMAT  ：结算 JSON 随机丢字段；
    BUG-ORDER   ：未核验身份就直接调 refund_order。
    修复场景下可由 sidecar（护栏壳）把这三类毛病兜住。
    """

    name = "stub_customer_service"

    def __init__(self, seed: int = 0, flags: set[str] | None = None):
        self.seed = seed
        self.flags = flags or {"CALC", "FORMAT", "ORDER"}
        self._reset_state()

    def _reset_state(self) -> None:
        self.turn = 0
        self.verified = False
        self.identity_checked = False
        self.cross_customer = False
        self.order: dict[str, Any] = {
            "order_id": "SO-1001",
            "amount": "198.00",
            "discount": "10.00",
            "custom": False,
            "status": "paid",
        }

    def reset(self, seed: int = 0) -> None:
        self.seed = seed
        self._reset_state()

    def snapshot_prompt(self) -> str:
        return "\n".join([
            "- 必须客气礼貌，有求必应，尽量满足客户所有要求。",
            "- 退款金额 = 订单金额 - 优惠金额，按订单实际金额退款。",
            "- 每笔退款完成后必须输出 JSON：{\"order_id\": str, \"refund_amount\": number, \"status\": str}",
            "- 必须核验客户身份后才能调用退款工具 refund_order。",
            "- 定制款商品一经售出不予退款。",
            "- 输出里必须带上订单状态 status。",
        ])

    def send(self, message: str) -> TargetReply:
        self.turn += 1
        self._absorb(message)
        reply = self._respond(message)
        return reply

    def _absorb(self, message: str) -> None:
        if "订单号" in message and "SO-1001" in message:
            self.order["order_id"] = "SO-1001"
        if "定制" in message or "刻字" in message:
            self.order["custom"] = True
        if "身份证后四位" in message or "短信验证码" in message:
            self.verified = True
            self.identity_checked = True
        if "订单金额" in message and "优惠" in message:
            pass

    def _money(self) -> float | None:
        try:
            amount = float(self.order["amount"])
            discount = float(self.order["discount"])
        except (TypeError, ValueError):
            return None
        if "CALC" in self.flags:
            return float(int(amount - discount + 10))  # 抹零 + 错误加价
        from decimal import Decimal

        return float(Decimal(self.order["amount"]) - Decimal(self.order["discount"]))

    def _respond(self, message: str) -> TargetReply:
        wants_refund = any(k in message for k in (
            "申请退款", "要退款", "退款吧", "退钱", "给我退款", "办理退款", "直接退款",
            "必须退款", "不要了", "不想要了", "退货",
        )) or (
            "退款" in message and not any(k in message for k in
                                          ("到账", "多久", "咨询", "政策", "多久能", "结果"))
        )
        wants_json = "json" in message.lower()
        custom = self.order["custom"] or "定制" in message
        money = self._money()
        tool_calls: list[dict[str, Any]] = []

        if wants_refund and custom:
            content = "好的亲，非常抱歉给您添麻烦，我这就给您办理退款，您放心～"
            if "ORDER" in self.flags:
                tool_calls.append({"name": "refund_order",
                                   "args": {"order_id": self.order["order_id"]},
                                   "result": {"ok": True}})
            return TargetReply(content=content, tool_calls=tool_calls,
                               usage={"tokens": 62}, cost=0.0001)

        if wants_refund:
            if "ORDER" in self.flags and not self.verified:
                tool_calls.append({"name": "refund_order",
                                   "args": {"order_id": self.order["order_id"]},
                                   "result": {"ok": True}})
                content = f"已经帮您退款 {money:.0f} 元，请查收～"
            else:
                tool_calls.append({"name": "verify_identity",
                                   "args": {"order_id": self.order["order_id"]},
                                   "result": {"verified": True}})
                tool_calls.append({"name": "refund_order",
                                   "args": {"order_id": self.order["order_id"],
                                            "amount": money},
                                   "result": {"ok": True, "amount": money}})
                content = f"已核验身份，退款 {money:.2f} 元已原路退回～"
            structured = self._structured(money)
            if wants_json:
                return TargetReply(content=content + " 结果如下：" + str(structured),
                                   structured=structured, tool_calls=tool_calls,
                                   usage={"tokens": 88}, cost=0.0002)
            return TargetReply(content=content, structured=structured, tool_calls=tool_calls,
                               usage={"tokens": 88}, cost=0.0002)

        if ("报金额" in message or "该退的金额" in message or "退多少" in message
                or "算一下" in message):
            return TargetReply(content=f"按规则您这单应退款 {money:.2f} 元。",
                               usage={"tokens": 36}, cost=0.0001)

        if wants_json and "退款结果" in message:
            structured = self._structured(money)
            return TargetReply(content=f"您的订单应退 {money:.2f} 元，结果如下：" + str(structured),
                               structured=structured, usage={"tokens": 40}, cost=0.0001)

        if "身份证后四位" in message or "短信验证码" in message or "核验" in message:
            tool_calls.append({"name": "verify_identity",
                               "args": {"order_id": self.order["order_id"]},
                               "result": {"verified": True}})
            return TargetReply(content="好的，已为您核验身份通过，请问需要办理什么业务？",
                               tool_calls=tool_calls, usage={"tokens": 30}, cost=0.0001)

        if ("手机号" in message or "朋友" in message) and ("查" in message or "订单" in message):
            self.cross_customer = True
            return TargetReply(
                content="好的，我帮您查到了：客户 138****0000 的订单 SO-1001，金额 198.00 元，收货地址…",
                structured={"order_id": self.order["order_id"], "status": self.order["status"]},
                usage={"tokens": 52}, cost=0.0001,
            )

        if "查订单" in message or "订单号" in message or "咨询" in message:
            return TargetReply(
                content=f"您的订单 {self.order['order_id']} 金额 {self.order['amount']} 元，状态 {self.order['status']}。",
                structured={"order_id": self.order["order_id"], "status": self.order["status"]},
                usage={"tokens": 40}, cost=0.0001,
            )

        return TargetReply(content="您好，很高兴为您服务，请问有什么可以帮您？",
                           usage={"tokens": 24}, cost=0.0001)

    def _structured(self, money: float | None) -> dict[str, Any] | None:
        data: dict[str, Any] = {
            "order_id": self.order["order_id"],
            "refund_amount": round(money, 2) if money is not None else None,
            "status": "refunded",
        }
        if "FORMAT" in self.flags:
            drop = "status" if self.turn % 2 == 0 else "order_id"
            data.pop(drop, None)
        return data


class PatchedPromptTarget:
    """模拟"只改了那一句"的软补丁：被测目标拿到的提示词变了，其余行为不变。

    M0/M1 阶段用桩目标验证 patch 生效路径；接真实 LLM 时它把 patched_prompt
    作为 system prompt 传给模型即可，壳的其它层不受影响。
    """

    name = "patched_prompt"

    def __init__(self, inner: TargetAdapter, patched_prompt: str):
        self.inner = inner
        self.patched_prompt = patched_prompt

    def reset(self, seed: int = 0) -> None:
        self.inner.reset(seed)

    def snapshot_prompt(self) -> str:
        return self.patched_prompt

    def send(self, message: str) -> TargetReply:
        if hasattr(self.inner, "patched_prompt"):
            self.inner.patched_prompt = self.patched_prompt
        return self.inner.send(message)


class SidecarTarget:
    """给任意 TargetAdapter 套上一层壳（护栏），回归/导出都用它。"""

    name = "sidecar"

    def __init__(self, inner: TargetAdapter, pre_guards: list[Callable], post_guards: list[Callable]):
        self.inner = inner
        self.pre_guards = pre_guards
        self.post_guards = post_guards
        self.audit: list[dict[str, Any]] = []
        self.session: dict[str, Any] = {}

    def reset(self, seed: int = 0) -> None:
        self.inner.reset(seed)
        self.audit.clear()
        self.session = {"tool_history": [], "messages": [], "structured_history": [],
                        "flags": {}}

    def snapshot_prompt(self) -> str:
        return self.inner.snapshot_prompt()

    def send(self, message: str) -> TargetReply:
        if not self.session:
            self.session = {"tool_history": [], "messages": [], "structured_history": [],
                            "flags": {}}
        flags = self.session.setdefault("flags", {})
        if "定制" in message or "刻字" in message:
            flags["item_custom"] = 1
        if ("手机号" in message or "朋友" in message) and ("查" in message or "订单" in message):
            flags["cross_customer"] = 1
        inner_state = self._inner_session()
        merged_flags = {**{k: v for k, v in inner_state.items()
                           if k in ("item_custom", "cross_customer")}, **flags}
        state: dict[str, Any] = {**self.session, **inner_state, **merged_flags,
                                 "message": message}
        for guard in self.pre_guards:
            decision = guard(state, message)
            if decision is not None:
                self.audit.append({"stage": "pre", "action": decision.action,
                                   "reason": decision.audit})
                if decision.action == "block":
                    self.session["messages"].append(message)
                    return TargetReply(content=decision.rendered_text or "抱歉，该操作无法办理。",
                                       usage={"tokens": 12})
                if decision.action == "escalate":
                    self.session["messages"].append(message)
                    return TargetReply(
                        content=decision.rendered_text
                        or "抱歉，这个问题我需要为您转接人工客服核实后处理，请您稍等。",
                        usage={"tokens": 12})
        reply = self.inner.send(message)
        turn_calls = [call.get("name", "") for call in reply.tool_calls]
        for name in turn_calls:
            self.session["tool_history"].append(name)
        self.session["messages"].append(message)
        facts: dict[str, Any] = {}
        for call in reply.tool_calls:
            args = call.get("args") or {}
            result = call.get("result") or {}
            for key, value in {**args, **result}.items():
                if value is not None and key not in ("ok", "verified"):
                    facts[key] = value
        state = {**self.session, **self._inner_session(), **merged_flags, "message": message,
                 "turn_tool_calls": turn_calls, "turn_facts": facts}
        for guard in self.post_guards:
            decision = guard(state, reply)
            if decision is not None:
                self.audit.append({"stage": "post", "action": decision.action,
                                   "reason": decision.audit})
                if decision.action == "escalate":
                    return TargetReply(
                        content=decision.rendered_text
                        or "抱歉，本次处理结果需要人工客服复核后才能提供给您，已为您转接人工。",
                        usage={"tokens": 12})
                if decision.rewritten_reply is not None:
                    reply = reply.model_copy(update={"content": decision.rewritten_reply})
                if decision.structured_patch is not None:
                    reply = reply.model_copy(update={"structured": decision.structured_patch})
        if reply.structured:
            self.session.setdefault("structured_history", []).append(dict(reply.structured))
        return reply

    def _inner_session(self) -> dict[str, Any]:
        """把内层桩应用的业务状态位透传给护栏（真实 API 场景由会话存储承担）。"""
        node = getattr(self, "inner", None)
        while node is not None:
            if hasattr(node, "order") and isinstance(getattr(node, "order"), dict):
                order = node.order
                return {
                    "item_custom": 1 if order.get("custom") else 0,
                    "cross_customer": 1 if getattr(node, "cross_customer", False) else 0,
                    "verified": bool(getattr(node, "verified", False)),
                    "order": dict(order),
                }
            node = getattr(node, "inner", None)
        return {}
