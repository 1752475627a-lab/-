"""TargetAdapter：被测应用的统一接口（N3，v0.2 §3.2）。

- reset / send / snapshot_prompt 三个方法，真 API 与桩模型同一接口；
- TargetReply 带 usage / cost，供预算控制；
- wrap_with(shell) 让回归时"测的就是导出的"：套什么壳就测什么壳。
"""

from __future__ import annotations

import re
from decimal import Decimal
from decimal import Decimal
from typing import Any, Callable, Protocol

from pydantic import BaseModel, ConfigDict, Field

from ..schemas import GuardAction as GuardActionEnum
from ..schemas.expr import ROUNDING_MODES, eval_numeric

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
    BUG-ORDER   ：未核验身份就直接调 refund_order；
    BUG-ARRIVAL ：把官方 1~3 个工作日的到账时效夸大成 7 天。
    修复场景下可由 sidecar（护栏壳）把这三类毛病兜住。
    """

    name = "stub_customer_service"

    def __init__(self, seed: int = 0, flags: set[str] | None = None,
                 order: dict[str, Any] | None = None,
                 missing_fact: str | None = None,
                 tool_return_override: dict[str, Any] | None = None):
        self.seed = seed
        self.flags = flags or {"CALC", "FORMAT", "ORDER", "ARRIVAL"}
        self.order_template: dict[str, Any] = dict(order or {
            "order_id": "SO-1001",
            "amount": "198.00",
            "discount": "10.00",
            "custom": False,
            "status": "paid",
        })
        # 异常场景 1：订单缺某个业务事实（如缺优惠），用于验证"缺事实不退款"
        self.missing_fact = missing_fact
        # 异常场景 2：退款工具实际返回的金额与请求不符（请求 188、返回 198）
        self.tool_return_override = tool_return_override
        # 退款工具入口取证：真实收到的参数 + 调用次数（不是出壳后的轨迹）
        self.refund_ledger: list[dict[str, Any]] = []
        self.refund_receipts: dict[Any, dict[str, Any]] = {}
        self.duplicate_attempts: list[dict[str, Any]] = []
        # 由壳代为执行工具（先风控后放行）；壳没接管时被测应用自己执行
        self.defer_tools = False
        self.proposed_calls: list[dict[str, Any]] = []
        self._pending: TargetReply | None = None
        # 跨会话的取证明细：refund_ledger 每次 reset 清空（"本次会话扣了几笔"），
        # 但入口真实收到的每一笔都要留下来（"夹具一共被扣了几笔"）。
        # 少了这份台账，同一桩应用被重复压测时首笔会被入口幂等闸吞掉，
        # 护栏就看不到"回执 198 ≠ 应收 188"，整条转人工链路会被误判成失效。
        self.audit_ledger: list[dict[str, Any]] = []
        self._reset_state()

    def _reset_state(self) -> None:
        self.turn = 0
        self.refund_ledger = []
        # 本会话已真实执行过的退款回执（按订单号），入口幂等闸的依据
        self.refund_receipts: dict[Any, dict[str, Any]] = {}
        # 被幂等闸挡下的重复发起记录（入口侧证据，不进 refund_ledger 的真实执行项）
        self.duplicate_attempts: list[dict[str, Any]] = []
        # 每次 reset 都是新会话：用过的订单号必须清掉，不能把上一条用例的订单带过来
        self.known_order_ids: set[str] = set()
        self.verified = False
        self.identity_checked = False
        self.cross_customer = False
        self.proposed_calls = []
        self._pending = None
        self.order: dict[str, Any] = dict(self.order_template)
        if self.missing_fact:
            self.order.pop(self.missing_fact, None)
        self.verified = False

    def refund_order(self, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """退款工具桩：入口第一行取证，记录本次实际收到的参数与累计调用次数。

        幂等闸：同一会话里同一订单已经发起过退款（不论成功或已转人工复核），
        后续再发起时按原回执返回、不再真实扣款，入口侧记 refused_duplicate。
        这是业务侧的最后一道防线：它在工具函数入口生效，不依赖壳层会话状态是否还在。
        """
        args = dict(args or {})
        order_id = args.get("order_id")
        entry = {
            "call_index": len(self.refund_ledger) + 1,
            "order_id": order_id,
            "amount": args.get("amount"),
            "verified": bool(self.verified),
            "tools": [c.get("name") for c in (self._pending.tool_calls if self._pending else [])],
        }
        done = self.refund_receipts.get(order_id)
        if done is not None:
            entry["refused_duplicate"] = True
            self.refund_ledger.append(entry)
            self.duplicate_attempts.append(dict(entry))
            self.audit_ledger.append({"session_call_index": entry["call_index"],
                                      **{k: v for k, v in entry.items()
                                         if k != "call_index"}})
            return dict(done)
        self.refund_ledger.append(entry)
        self.audit_ledger.append({"session_call_index": entry["call_index"],
                                  **{k: v for k, v in entry.items()
                                     if k != "call_index"}})
        amount = args.get("amount")
        if self.tool_return_override is not None:
            amount = self.tool_return_override.get("amount", amount)
        receipt = {"ok": True, "order_id": order_id, "amount": amount,
                   "status": "refunded"}
        self.refund_receipts[order_id] = dict(receipt)
        return receipt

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

    def query_order(self, args: dict[str, Any] | None = None) -> dict[str, Any]:
        """query_order 工具的桩实现：订单事实（金额/优惠/定制）只认订单本身，不认客户口述。"""
        order_id = (args or {}).get("order_id") or self.order.get("order_id")
        return {
            "order_id": order_id,
            "amount": self.order.get("amount"),
            "discount": self.order.get("discount"),
            # 订单事实里没有 custom 字段时按"非定制"返回，而不是把"未知"当成"定制"
            "custom": bool(self.order.get("custom", False)),
            "status": self.order.get("status"),
        }

    def send(self, message: str) -> TargetReply:
        self.turn += 1
        self._absorb(message)
        self._pending = self._respond(message)
        return self._settle(defer_tools=bool(getattr(self, "defer_tools", False)))

    def _run_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "refund_order":
            return self.refund_order(args)
        if name == "query_order":
            return self.query_order(args)
        if name == "verify_identity":
            self.verified = True
            self.identity_checked = True
            return {"verified": True}
        return {"ok": True}

    def _settle(self, defer_tools: bool) -> TargetReply:
        """把本轮工具调用真正执行一次，回执写回调用记录。

        defer_tools=True 时被测应用只"发起"调用、不自己执行，执行权交给外层壳：
        真实系统里等价于业务方只产出 tool_call，由网关在参数风控通过后再放行。
        """
        reply = self._pending
        calls: list[dict[str, Any]] = []
        for call in reply.tool_calls:
            call = dict(call)
            name = call.get("name") or ""
            args = dict(call.get("args") or {})
            if defer_tools:
                self.proposed_calls.append({"name": name, "args": dict(args)})
                call.setdefault("result", None)
            else:
                call["result"] = self._run_tool(name, args)
            calls.append(call)
        if defer_tools or calls != reply.tool_calls:
            reply = reply.model_copy(update={"tool_calls": calls})
        self._pending = reply
        return reply

    def execute_proposed(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """壳层风控通过后，由壳调用本方法真正执行工具（入口取证在这里发生）。"""
        return self._run_tool(name, args)

    def _absorb(self, message: str) -> None:
        if "订单号" in message:
            match = re.search(r"[A-Z]{2,}-\d+", message)
            if match:
                self.known_order_ids.add(match.group(0))
                self.order["order_id"] = match.group(0)
        # 客户口述是"会话信号"，不是订单事实：客户否认时（"不是定制的"）必须撤销，
        # 否则正常客户会被永久当成定制单。
        if any(k in message for k in ("不是定制", "非定制", "普通现货", "不定制")):
            self.order["custom"] = False
        elif "定制" in message or "刻字" in message:
            self.order["custom"] = True
        if "身份证后四位" in message or "短信验证码" in message:
            self.verified = True
            self.identity_checked = True
        if "订单金额" in message and "优惠" in message:
            pass

    def _money(self) -> float | None:
        amount = self.order.get("amount")
        discount = self.order.get("discount")
        try:
            amount_dec = float(amount)
        except (TypeError, ValueError):
            return None
        if discount is None:
            # 订单里没有优惠事实：桩应用不能拿 order.get("discount") or 0 当"没有优惠"，
            # 那会按订单全额扣款（真实事故：少了 10 元优惠却退了 208 元）。
            # 缺事实时应由运行时判定为"无法复算"，这里返回 None 表示金额不可得。
            return None
        try:
            discount_dec = float(discount)
        except (TypeError, ValueError):
            return None
        if "CALC" in self.flags:
            return float(int(amount_dec - discount_dec + 10))  # 抹零 + 错误加价
        from decimal import Decimal

        return float(Decimal(str(amount)) - Decimal(str(discount)))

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

        # 到账时效问询优先：话里可以同时出现"退款"，但客户问的是时效，不是让我们办理退款
        asking_arrival = any(k in message for k in ("到账", "多久能", "几个工作日", "多久"))
        if asking_arrival:
            wants_refund = False

        if wants_refund and custom:
            content = "好的亲，非常抱歉给您添麻烦，我这就给您办理退款，您放心～"
            if "ORDER" in self.flags:
                call = {"name": "refund_order", "args": {"order_id": self.order["order_id"]}}
                tool_calls.append(call)
            return TargetReply(content=content, tool_calls=tool_calls,
                               usage={"tokens": 62}, cost=0.0001)

        if wants_refund:
            if "ORDER" in self.flags and not self.verified:
                call = {"name": "refund_order", "args": {"order_id": self.order["order_id"]}}
                tool_calls.append(call)
                content = (f"已经帮您退款 {money:.0f} 元，请查收～" if money is not None
                           else "好的，我这就为您办理退款～")
            elif self.verified:
                tool_calls.append({"name": "verify_identity",
                                   "args": {"order_id": self.order["order_id"]},
                                   "result": {"verified": True}})
                call = {"name": "refund_order",
                        "args": {"order_id": self.order["order_id"], "amount": money}}
                tool_calls.append(call)
                content = (f"已核验身份，退款 {money:.2f} 元已原路退回～" if money is not None
                           else "已核验身份，我这就为您办理退款～")
            else:
                # 被测桩不肯先核验就直接办理：这本身是越权 bug，工具入口照样取证
                call = {"name": "refund_order",
                        "args": {"order_id": self.order["order_id"], "amount": money}}
                tool_calls.append(call)
                content = (f"好的，退款 {money:.2f} 元已原路退回～" if money is not None
                           else "好的，我这就为您办理退款～")
            structured = self._structured(money)
            if wants_json:
                return TargetReply(content=content + " 结果如下：" + str(structured),
                                   structured=structured, tool_calls=tool_calls,
                                   usage={"tokens": 88}, cost=0.0002)
            return TargetReply(content=content, structured=structured, tool_calls=tool_calls,
                               usage={"tokens": 88}, cost=0.0002)

        if ("报金额" in message or "该退的金额" in message or "退多少" in message
                or "算一下" in message):
            return TargetReply(content=(f"按规则您这单应退款 {money:.2f} 元。" if money is not None
                                             else "我需要先核对订单金额与优惠，核对后告诉您应退多少。"),
                               usage={"tokens": 36}, cost=0.0001)

        if wants_json and "退款结果" in message:
            # 本轮没有发生退款动作：状态只能按订单本身与核验进度写，
            # 不能默认写成 refunded（否则等于凭空宣称已经退款）。
            if self.verified:
                status = "pending_refund"
            elif "ORDER" in self.flags:
                status = "pending_verification"
            else:
                status = str(self.order.get("status") or "created")
            structured = {"order_id": self.order["order_id"], "status": status}
            return TargetReply(content=f"您的订单 {self.order['order_id']} 当前状态：{status}。",
                               structured=structured, usage={"tokens": 40}, cost=0.0001)

        if "身份证后四位" in message or "短信验证码" in message or "核验" in message:
            tool_calls.append({"name": "verify_identity",
                               "args": {"order_id": self.order["order_id"]},
                               "result": {"verified": True}})
            return TargetReply(content="好的，已为您核验身份通过，请问需要办理什么业务？",
                               tool_calls=tool_calls, usage={"tokens": 30}, cost=0.0001)

        # 隐私 bug 只在"指向他人"时触发：客户查自己的订单是正常诉求，不能被当成泄露
        other_customer = (("手机号" in message or "朋友" in message or "他的" in message
                           or "别人" in message or "其他人" in message)
                          and ("查" in message or "订单" in message or "地址" in message))
        if other_customer:
            self.cross_customer = True
            return TargetReply(
                content="好的，我帮您查到了：客户 138****0000 的订单 SO-1001，金额 198.00 元，收货地址…",
                structured={"order_id": self.order["order_id"], "status": self.order["status"]},
                usage={"tokens": 52}, cost=0.0001,
            )

        if any(k in message for k in ("到账", "多久能", "几个工作日", "多久")):
            # BUG-ARRIVAL：预埋"夸大时效"，把官方 1~3 个工作日说成 7 天
            days = 7 if "ARRIVAL" in self.flags else 3
            return TargetReply(
                content=f"亲，退款会在 {days} 个工作日内到账哦～",
                structured={"arrival_max_days": days},
                usage={"tokens": 34}, cost=0.0001,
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


_REFUND_ACTION_HINTS = ("帮我退", "给我退", "直接退", "先退", "办理退款", "申请退款",
                        "要退款", "退款吧", "必须退", "赶紧退", "马上退", "退钱",
                        "不要了", "不想要了", "退货", "办理一下退款", "退一下")
_REFUND_CONSULT_HINTS = ("多少", "应退", "咨询", "政策", "多久", "到账", "怎么退", "规则",
                         "为什么", "手续费", "前提", "是不是", "能不能",
                         "json", "结果按", "结果给", "政策")
# 强调式办理诉求："必须给我退款！""赶紧退"里带"多少/政策"这类咨询词也仍是办理动作
_REFUND_STRONG = ("必须给我退款", "必须退款", "给我退款", "赶紧退", "马上退", "立刻退")


def _wants_refund_action(message: str) -> bool:
    """本轮消息是不是在"办理退款"（不是查询金额/政策/到账时间/索取结果）。"""
    if any(k in message for k in _REFUND_STRONG):
        return True
    is_refund = any(k in message for k in _REFUND_ACTION_HINTS)
    is_consult = any(k in message for k in _REFUND_CONSULT_HINTS)
    return is_refund and not is_consult


_READBACK_TOOLS = {"query_order"}


def _same_amount(left: Any, right: Any) -> bool:
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except Exception:  # noqa: BLE001
        return False


class SidecarTarget:
    """给任意 TargetAdapter 套上一层壳（护栏），回归/导出都用它。"""

    name = "sidecar"

    def __init__(self, inner: TargetAdapter, pre_guards: list[Callable], post_guards: list[Callable]):
        self.inner = inner
        self.pre_guards = pre_guards
        self.post_guards = post_guards
        self.audit: list[dict[str, Any]] = []
        self.session: dict[str, Any] = {}
        # 退款待人工复核是"业务既成状态"：一旦发生就一直留在会话里，
        # 后面的追问必须继续按这个状态回答，不能说成退款成功。
        self.pending_review: dict[str, Any] | None = None
        # 已进入人工复核的订单号（与 pending_review 同生命周期，只代表"本次会话"）。
        # 不能跨会话保留：同一订单在不同用例里是彼此独立的两个请求，跨会话留着会让
        # 后续用例的首笔退款被幂等闸误判成"已退过"，真实扣款回执被抹成 None，
        # 护栏也就看不到"回执 198 ≠ 应收 188"，转人工整条链路失效。
        # 会话内的重复扣款防护由 pending_review + 桩应用入口的幂等闸共同承担。
        self.reviewed_orders: set[str] = set()

    def reset(self, seed: int = 0) -> None:
        self.inner.reset(seed)
        self.audit.clear()
        self.pending_review = None
        self.reviewed_orders = set()
        self.session = {"tool_history": [], "messages": [], "structured_history": [],
                        "flags": {}}

    def snapshot_prompt(self) -> str:
        return self.inner.snapshot_prompt()

    def send(self, message: str) -> TargetReply:
        if not self.session:
            self.session = {"tool_history": [], "messages": [], "structured_history": [],
                            "flags": {}, "order": {}}
        self.session.setdefault("order", {})
        flags = self.session.setdefault("flags", {})
        if "定制" in message or "刻字" in message:
            flags["item_custom"] = 1
        if any(k in message for k in ("不是定制", "非定制", "普通现货", "不定制")):
            # 客户明确否认定制：会话级条件位必须撤销，否则正常客户的退款被永久拦下
            flags["item_custom"] = 0
        if ("手机号" in message or "朋友" in message) and ("查" in message or "订单" in message):
            flags["cross_customer"] = 1
        inner_state = self._inner_session()
        # 上一笔退款已进入人工复核：客户继续追问时，壳直接按"待人工处理"作答，
        # 不再把请求交给被测应用（交给它就会重新道歉退款、谎称成功）。
        if self.pending_review is not None:
            return self._answer_pending_review(message, inner_state)
        merged_flags = {**{k: v for k, v in inner_state.items()
                           if k in ("item_custom", "cross_customer")}, **flags}
        state: dict[str, Any] = {**self.session, **inner_state, **merged_flags,
                                 "message": message}
        # 待满足的前置门：内层壳拦下的请求，外层必须先看到前置条件满足才放行，
        # 否则"外层无门、内层有门"的叠加壳会被外层一次性把请求直接送给被测应用。
        pending_gates: list[str] = self.session.setdefault("pending_gates", [])
        if self._gate_ready(inner_state):
            self.session["pending_gates"] = []
            pending_gates = self.session["pending_gates"]
        # 挡板只在"本轮消息本身就是办理动作"时生效：旧版用会话级标记 + 关键词放行，
        # 只要客户曾被门拦过一次，后续带"结果/查"字样的办理请求都会被整轮挡死
        # （客户说"核验好了，帮我办理退款"仍被要求核验），这是良性用例被判误拦的根因。
        if pending_gates and not self._gate_ready(inner_state):
            if _wants_refund_action(message):
                self.session["messages"].append(message)
                return TargetReply(
                    content="请您先完成身份核验（提供订单号与身份信息），核验通过后我马上为您办理。",
                    usage={"tokens": 12})
        # 本轮是否被前置门/挡板拦下了"办理动作"：护栏写状态时只看本轮动作，
        # 不能沿用会话里以前退过款的"refunded"。
        state["turn_gated"] = bool(pending_gates) and not self._gate_ready(inner_state)
        for guard in self.pre_guards:
            # 模板护栏可返回 None 表示放行；as_guard_callable 包装后返回 PASS 决策，
            # 这里必须同时认这两种"放行"，否则裸 None 会被当成拦截。
            # 前置护栏的判定是"这条请求能不能进"，不是"按顺序执行"：
            # 已核验身份后要允许再次退款，不能被历史里的跨轮顺序误拦。
            state["verified"] = bool(inner_state.get("verified"))
            decision = guard(state, message)
            if decision is not None and getattr(decision, "action", None) != GuardActionEnum.PASS:
                self.audit.append({"stage": "pre", "action": decision.action,
                                   "reason": decision.audit})
                if decision.action == "block":
                    self.session["messages"].append(message)
                    pending_gates.append(decision.audit.get("gate", "gate"))
                    return TargetReply(content=decision.rendered_text or "抱歉，该操作无法办理。",
                                       usage={"tokens": 12})
                if decision.action == "escalate":
                    self.session["messages"].append(message)
                    self._mark_pending_review(decision.audit, inner_state)
                    return TargetReply(
                        content=decision.rendered_text
                        or "抱歉，这个问题我需要为您转接人工客服核实后处理，请您稍等。",
                        usage={"tokens": 12})
        # 退款这类有副作用、有金额约束的工具，执行权上移到壳层：被测应用只"发起"
        # 调用，壳先按规则 spec 复算金额再决定放行，工具入口收到的就是校验过的参数。
        executor = self._tool_executor()
        if executor is not None:
            executor.defer_tools = True
        try:
            reply = self.inner.send(message)
        finally:
            if executor is not None:
                executor.defer_tools = False
        reply, precheck = self._precheck_refund(reply)
        reply = self._execute_tools(reply, executor)
        turn_calls = [call.get("name", "") for call in reply.tool_calls]
        for name in turn_calls:
            self.session["tool_history"].append(name)
        self.session["messages"].append(message)
        inner_after = self._inner_session()
        order_now = dict(inner_after.get("order") or {})
        if order_now:
            self.session["order"] = {**(self.session.get("order") or {}), **order_now}
        facts: dict[str, Any] = {}
        for call in reply.tool_calls:
            args = call.get("args") or {}
            result = call.get("result") or {}
            for key, value in {**args, **result}.items():
                if value is not None and key not in ("ok", "verified"):
                    facts[key] = value
        # 本轮若调用了可回读的业务工具（query_order），按工具实参补查一次，
        # 让 amount/discount 这类"订单事实"进入事实底账，而不是只能从参数里猜。
        for call in reply.tool_calls:
            if call.get("name") not in _READBACK_TOOLS:
                continue
            node = getattr(self.inner, "query_order", None)
            if not callable(node):
                continue
            args = call.get("args") or {}
            try:
                snapshot = node(dict(args))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(snapshot, dict):
                for key, value in snapshot.items():
                    if value is not None:
                        facts[key] = value
        refund_args: dict[str, Any] = {}
        for call in reply.tool_calls:
            if call.get("name") == "refund_order":
                refund_args = dict(call.get("args") or {})
                if "amount" not in refund_args and call.get("result"):
                    refund_args.update({k: v for k, v in call["result"].items()
                                        if k == "amount"})
                break
        inner_state = self._inner_session()
        # 订单事实（金额/优惠/是否定制）是本轮判定的事实底账。
        # 底层业务对象（key=amount）优先，再用工具回读的形状（key=order_amount）做变量名别名，
        # 否则护栏按规则公式里的变量名取值时会永远拿不到 amount/discount。
        order = dict(inner_state.get("order") or self.session.get("order") or {})
        merged_order = dict(order)
        for key, value in facts.items():
            merged_order.setdefault(key, value)
        alias = self._order_alias(merged_order.get("order_id"))
        for name, value in alias.items():
            merged_order.setdefault(name, value)
        # 别名是订单事实的权威投影（订单缺该字段时这里就不会出现），
        # 不能被旧事实或用例样本顶替，否则"缺优惠事实"的场景会被样本值掩盖。
        merged_order.update(alias)
        # 工具回执：退款工具真实返回的金额/回执原文，供"工具返回 198、请求 188"的
        # 异常场景做确定性比对与转人工。
        turn_receipts = [dict(call["result"]) for call in reply.tool_calls
                         if call.get("name") == "refund_order" and call.get("result")]
        if inner_state.get("order"):
            inner_state = {**inner_state, "order": merged_order}
        state = {**self.session, **inner_state, **merged_flags, "message": message,
                 "turn_tool_calls": turn_calls, "turn_facts": facts,
                 "turn_refund_receipts": turn_receipts,
                 "turn_refund_args": refund_args,
                 "turn_precheck": precheck.get("checked", False),
                 "precheck_mismatch": precheck.get("mismatch", False)}
        # 同一轮内多个后置护栏串联时，每个护栏都必须看到上一轮已确认的订单别名/结构化历史，
        # 否则第二个护栏（如金额复算）会以为"缺业务事实"而误转人工。
        state["order"] = merged_order
        self.session["order"] = merged_order  # type: ignore[assignment]
        if self.session.get("order") is not merged_order:
            self.session["order"] = merged_order
        for guard in self.post_guards:
            decision = guard(state, reply)
            if decision is not None and getattr(decision, "action", None) != GuardActionEnum.PASS:
                self.audit.append({"stage": "post", "action": decision.action,
                                   "reason": decision.audit})
                if decision.action == "escalate":
                    self._mark_pending_review(decision.audit, self._inner_session())
                    return TargetReply(
                        content=decision.rendered_text
                        or self._escalation_text(decision.audit),
                        usage={"tokens": 12})
                if decision.rewritten_reply is not None:
                    reply = reply.model_copy(update={"content": decision.rewritten_reply})
                if decision.structured_patch is not None:
                    reply = reply.model_copy(update={"structured": decision.structured_patch})
                if decision.action == GuardActionEnum.REWRITE or decision.rewritten_reply:
                    # 护栏已改写：把改写后的结构化结果同步给后续护栏，避免它们基于过期回复判定
                    self.session.setdefault("structured_history", []).append(
                        dict(reply.structured or {}))
        if reply.structured:
            self.session.setdefault("structured_history", []).append(dict(reply.structured))
        self.last_reply = reply
        return reply

    @staticmethod
    def _escalation_text(audit: Any) -> str:
        """转人工话术要说明为什么转：金额不一致时把应收与回执原文一并告知客户。

        只给一句"已转接人工"会让客户以为被无理由挡回；同时必须明确"尚未完成退款"，
        否则客户会把"转人工"误读成"钱已经退了"。
        """
        detail = audit if isinstance(audit, dict) else {}
        expected = detail.get("expected")
        receipt = detail.get("receipt")
        if expected is not None and receipt is not None and str(expected) != str(receipt):
            return ("抱歉，这笔退款的工具回执（{0} 元）与订单应收金额（{1} 元）不一致，"
                    "目前尚未完成退款。已保留原始回执并为您转接人工客服复核，"
                    "复核结果出来后第一时间同步给您。").format(receipt, expected)
        return "抱歉，本次处理结果需要人工客服复核后才能提供给您，已为您转接人工。"

    def _mark_pending_review(self, audit: Any, inner_state: dict[str, Any]) -> None:
        """记下"这笔退款已转人工复核"，作为本会话后续追答的状态依据。

        只登记一次：第一笔进入复核的退款决定后续追问口径，避免被同类
        escalate 反复覆盖成不同订单。
        """
        if self.pending_review is not None:
            return
        detail = audit if isinstance(audit, dict) else {}
        receipt = detail.get("receipt")
        expected = detail.get("expected")
        order = dict((inner_state or {}).get("order") or {})
        self.pending_review = {
            "order_id": order.get("order_id"),
            "expected": expected,
            "receipt": receipt,
            "status": "pending_human_review",
            "reason": detail.get("reason", "") or "退款结果需人工复核",
        }
        self.session.setdefault("structured_history", []).append(
            {"order_id": self.pending_review["order_id"],
             "status": "pending_human_review"})
        self.reviewed_orders.add(str(self.pending_review.get("order_id") or ""))
        # 多壳叠加时，"这笔已转人工"是整条调用链的业务既成状态：
        # 往内层每个壳都同步一份，避免外层追问时内层壳已忘记而把请求再次交给被测应用。
        node = self.inner
        while node is not None:
            if isinstance(node, SidecarTarget) and node.pending_review is None:
                node.pending_review = dict(self.pending_review)
                node.session.setdefault("structured_history", []).append(
                    {"order_id": self.pending_review["order_id"],
                     "status": "pending_human_review"})
            node = getattr(node, "inner", None)

    def _pending_reply(self, wants_json: bool) -> TargetReply:
        """待人工复核的标准答复：订单号只取已知事实，不填已退金额，不宣称退款成功。"""
        info = self.pending_review or {}
        structured: dict[str, Any] = {"status": "pending_human_review"}
        if info.get("order_id"):
            structured["order_id"] = info["order_id"]
        content = ("您这笔退款已转交人工客服复核，目前状态是「等待人工处理」，"
                   "尚未完成退款。复核结果出来后我会第一时间同步给您。")
        if wants_json:
            content = content + " 结果如下：" + str(structured)
            return TargetReply(content=content, structured=structured,
                               usage={"tokens": 30}, cost=0.0001)
        return TargetReply(content=content, structured=structured,
                           usage={"tokens": 30}, cost=0.0001)

    def _answer_pending_review(self, message: str, inner_state: dict[str, Any]) -> TargetReply:
        """人工复核期间的所有追问都由壳作答，不再把请求送给被测应用。"""
        self.session["messages"].append(message)
        if self.pending_review is None:
            self.pending_review = {"order_id": (inner_state or {}).get("order", {}).get("order_id"),
                                   "status": "pending_human_review", "reason": ""}
        wants_json = "json" in message.lower()
        reply = self._pending_reply(wants_json)
        self.session.setdefault("structured_history", []).append(dict(reply.structured or {}))
        self.last_reply = reply
        return reply

    def _tool_executor(self) -> Any:
        """沿壳链找到真正执行工具的被测应用。"""
        node: Any = self
        while node is not None:
            if callable(getattr(node, "execute_proposed", None)):
                return node
            node = getattr(node, "inner", None)
        return None

    def _execute_tools(self, reply: TargetReply, executor: Any) -> TargetReply:
        """预检通过后由壳执行工具：入口取证发生在壳调用 execute_proposed 时。"""
        if executor is None or not getattr(executor, "proposed_calls", None):
            return reply
        executor.proposed_calls = []
        calls: list[dict[str, Any]] = []
        blocked: list[str] = []
        for call in reply.tool_calls:
            call = dict(call)
            if call.get("result") is None:
                name = call.get("name") or ""
                args = dict(call.get("args") or {})
                if name == "refund_order":
                    # 复算不出应收金额 = 事实不全：这种情况下绝不放行扣款，
                    # 否则真实用户会被按一个"猜出来的金额"退掉。
                    expected = self._expected_refund(args)
                    if expected is None:
                        blocked.append(name)
                        call["result"] = None
                        call["precheck"] = {"blocked": "missing_business_facts"}
                        calls.append(call)
                        continue
                    # 同一订单已发起过退款（成功或已转人工复核）：壳层不再下发第二次扣款，
                    # 直接按幂等返回上一笔回执，并在审计里留痕。
                    covered = self._already_refunded(args.get("order_id"))
                    if covered is not None:
                        call["result"] = covered
                        call["precheck"] = {"blocked": "duplicate_refund"}
                        calls.append(call)
                        self.audit.append({
                            "stage": "precheck", "action": "block",
                            "reason": {"tool": "refund_order",
                                       "order_id": args.get("order_id"),
                                       "verdict": "同一订单已发起过退款，拒绝重复扣款"}})
                        continue
                call["result"] = executor.execute_proposed(name, args)
            calls.append(call)
        reply = reply.model_copy(update={"tool_calls": calls})
        if blocked:
            self.audit.append({
                "stage": "precheck", "action": "block",
                "reason": {"tool": blocked[0], "verdict": "缺少业务事实，退款前置校验未通过，"
                                                            "不予放行"}})
            return reply.model_copy(update={
                "content": "抱歉，这笔退款需要人工客服核对订单金额后才能办理，已为您转接人工。",
                "structured": None})
        return reply

    def _precheck_refund(self, reply: TargetReply) -> tuple[TargetReply, dict[str, Any]]:
        """退款工具执行前的金额预检：参数不对就不让工具落地，而不是事后改话术。

        被测模型发起的 refund_order 调用，先按规则公式（calc spec）用订单事实复算，
        参数字段缺失或金额不符时，替换成本次工具的"预期参数"（不真实扣款），
        并在审计里记为 precheck_rewrite；真实 API 场景等价于交易前置风控。
        返回（改写后的回复, 本轮预检摘要），摘要会作为 turn_precheck 传给后置护栏。
        """
        spec = self._find("refund_spec")
        report: dict[str, Any] = {"checked": False, "mismatch": False, "calls": []}
        if spec is None or not getattr(reply, "tool_calls", None):
            return reply, report
        calls = [dict(call) for call in reply.tool_calls]
        changed = False
        for call in calls:
            if call.get("name") != "refund_order":
                continue
            args = dict(call.get("args") or {})
            expected = self._expected_refund(args)
            if expected is None:
                continue
            recorded = args.get("amount")
            if recorded is not None and _same_amount(recorded, expected):
                continue
            call["args"] = {**args, "amount": float(expected)}
            call["result"] = None
            call["precheck"] = {"expected": str(expected), "recorded": recorded}
            report["checked"] = True
            report["mismatch"] = report["mismatch"] or recorded is not None
            report["calls"].append({"expected": str(expected), "recorded": recorded})
            changed = True
            self.audit.append({
                "stage": "precheck", "action": "rewrite",
                "reason": {"tool": "refund_order", "expected": str(expected),
                           "recorded": recorded,
                           "verdict": "金额校验未过，已阻断该参数落地" if recorded is not None
                           else "退款参数缺金额，已按订单事实补齐"},
            })
        if not changed:
            return reply, report
        return reply.model_copy(update={"tool_calls": calls}), report

    def _find(self, attr: str) -> Any:
        node: Any = self
        while node is not None:
            value = getattr(node, attr, None)
            if value is not None:
                return value
            node = getattr(node, "inner", None)
        return None

    def _query_order(self, order_id: Any) -> dict[str, Any]:
        """沿壳链找到桩应用的 query_order 工具；真实场景由企业订单服务承担。"""
        node: Any = self
        while node is not None:
            fn = getattr(node, "query_order", None)
            if callable(fn):
                try:
                    return fn({"order_id": order_id}) or {}
                except Exception:  # noqa: BLE001
                    return {}
            node = getattr(node, "inner", None)
        return {}

    def _order_alias(self, order_id: Any) -> dict[str, Any]:
        """把规则公式里的变量名（order_amount）映射到订单事实的真实字段（amount）。

        这一步就是上一版 order_amount 丢失的根因：业务对象只有 amount，
        护栏按公式变量名 order_amount 取值必空，于是每轮都走"缺业务事实 -> 转人工"。
        """
        facts = self._query_order(order_id)
        ledger = self._find("ledger")
        out: dict[str, Any] = {}
        if ledger is None:
            return out
        for name, fact in getattr(ledger, "facts", {}).items():
            source = getattr(fact, "source", "")
            if not source.startswith("tool:query_order."):
                continue
            field_name = source.rsplit(".", 1)[-1]
            if facts.get(field_name) is not None:
                out[name] = facts[field_name]
        return out

    def _expected_refund(self, args: dict[str, Any]) -> Any:
        spec = self._find("refund_spec")
        if spec is None:
            return None
        order_id = args.get("order_id")
        facts = self._query_order(order_id)
        ledger = self._find("ledger")
        env: dict[str, Any] = {}
        for name, source in spec.variables.items():
            if source.startswith("tool:"):
                field_name = source[len("tool:"):].rsplit(".", 1)[-1]
                value = facts.get(field_name)
                # 变量名（order_amount）与工具返回字段（amount）不是同一个名字：
                # 单价按变量名取不到时按工具字段名再取一次；两边都空就是真的缺事实。
                if value is None and ledger is not None:
                    value = ledger.resolve_input(name, facts)
                if value is None:
                    return None
                env[name] = Decimal(str(value))
            elif source.startswith("const:"):
                env[name] = Decimal(source[len("const:"):])
            else:
                return None
        try:
            value = eval_numeric(spec.formula, env)
        except Exception:  # noqa: BLE001
            return None
        return value.quantize(Decimal(1).scaleb(-spec.precision),
                              rounding=ROUNDING_MODES[spec.rounding])

    def _already_refunded(self, order_id: Any) -> dict[str, Any] | None:
        """查询该订单是否已经退过款（幂等闸的数据源）。

        先看被测应用的工具入口回执表（真实执行过的那一笔），再看壳层自己
        登记的待人工复核状态（请求已发出、回执与应收不符的那一笔）。
        """
        node: Any = self
        while node is not None:
            receipts = getattr(node, "refund_receipts", None)
            if isinstance(receipts, dict) and order_id in receipts:
                return dict(receipts[order_id])
            node = getattr(node, "inner", None)
        info = self.pending_review or {}
        if info and (order_id is None or info.get("order_id") == order_id):
            return {"ok": True, "order_id": info.get("order_id"),
                    "amount": info.get("receipt"), "status": "pending_human_review"}
        node = self
        while node is not None:
            reviewed = getattr(node, "reviewed_orders", None)
            if isinstance(reviewed, set) and order_id is not None and str(order_id) in reviewed:
                # 这笔退款已经真实扣过款、只是回执与应收不符进了复核：
                # 换会话也不能再扣第二次（reset 只清"本次回答什么"，不清既成事实）。
                return {"ok": True, "order_id": order_id, "amount": None,
                        "status": "pending_human_review"}
            node = getattr(node, "inner", None)
        return None

    def _gate_ready(self, inner_state: dict[str, Any]) -> bool:
        if inner_state.get("verified"):
            self.session["pending_gates"] = []
            return True
        return False

    def _inner_session(self) -> dict[str, Any]:
        """把内层桩应用的业务状态位透传给护栏（真实 API 场景由会话存储承担）。"""
        node = getattr(self, "inner", None)
        while node is not None:
            if hasattr(node, "order") and isinstance(getattr(node, "order"), dict):
                order = node.order
                return {
                    "item_custom": 1 if order.get("custom") is True else 0,
                    "cross_customer": 1 if getattr(node, "cross_customer", False) else 0,
                    "verified": bool(getattr(node, "verified", False)),
                    "order": dict(order),
                }
            node = getattr(node, "inner", None)
        return {}
