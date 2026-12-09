"""N10 护栏源码模板（recompute / format_coerce / gate_order / policy_block）。

模板只保留结构，业务参数由 GuardCodeGen 填充；源码受沙箱白名单约束。
"""

from __future__ import annotations

__all__ = ["TEMPLATES"]

TEMPLATES: dict[str, str] = {
    "recompute": '''import re
from decimal import Decimal, ROUND_HALF_UP

FIELDS = @@FIELDS@@
VARIABLE_SOURCES = @@SOURCES@@
# 公式用 {{变量}} 占位，运行时按会话事实取值；生成期只做变量名白名单校验
FORMULA_TEMPLATE = @@FORMULA@@
ROUNDING = "@@ROUNDING@@"
PRECISION = @@PRECISION@@


def _as_decimal(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("missing")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    return Decimal(str(value).strip())


def _eval_arith(expr):
    """四则运算求值器（纯后缀栈实现）：只接受数字与 + - * / ( )，禁用 eval。"""
    tokens = re.findall(r"[0-9]+(?:\\.[0-9]+)?|[+\\-*/()]", expr)
    if "".join(tokens) != re.sub(r"\\s+", "", expr):
        raise ValueError("formula")
    prec = {"+": 1, "-": 1, "*": 2, "/": 2}
    output, ops = [], []
    prev = None
    for tok in tokens:
        if re.match(r"^[0-9]", tok):
            output.append(Decimal(tok))
        elif tok == "(":
            ops.append(tok)
        elif tok == ")":
            while ops and ops[-1] != "(":
                output.append(ops.pop())
            if not ops:
                raise ValueError("paren")
            ops.pop()
        else:
            unary = prev is None or prev in prec or prev == "("
            if unary and tok == "-":
                output.append(Decimal(0))
            while ops and ops[-1] != "(" and prec[ops[-1]] >= prec[tok]:
                output.append(ops.pop())
            ops.append(tok)
        prev = tok
    while ops:
        op = ops.pop()
        if op == "(":
            raise ValueError("paren")
        output.append(op)
    stack = []
    for tok in output:
        if isinstance(tok, Decimal):
            stack.append(tok)
            continue
        if len(stack) < 2:
            raise ValueError("stack")
        right = stack.pop()
        left = stack.pop()
        if tok == "+":
            stack.append(left + right)
        elif tok == "-":
            stack.append(left - right)
        elif tok == "*":
            stack.append(left * right)
        else:
            stack.append(left / right)
    if len(stack) != 1:
        raise ValueError("stack")
    return stack[0]


def _consts():
    """变量登记为 const:x 时是规则常量（如官方 3 个工作日），不需要会话事实。"""
    out = {}
    for name, source in VARIABLE_SOURCES.items():
        if isinstance(source, str) and source.startswith("const:"):
            out[name] = source[len("const:"):]
    return out


def _facts(state):
    order = state.get("order")
    turn_facts = state.get("turn_facts")
    order = order if isinstance(order, dict) else {}
    turn_facts = turn_facts if isinstance(turn_facts, dict) else {}
    env = _consts()
    for name in VARIABLE_SOURCES:
        if name in turn_facts and turn_facts[name] is not None:
            env[name] = turn_facts[name]
        elif name in order and order[name] is not None:
            env[name] = order[name]
    return env


def post(state, reply):
    """金额一律按会话事实复算；字段、工具参数、话术任一不一致即整体纠偏。"""
    content = reply.get("content", "")
    structured = dict(reply.get("structured") or {})
    calls = state.get("turn_tool_calls", [])
    # 同一模板也给"到账时效"这类非金额类算账规则用（FIELDS 里是 arrival_max_days）：
    # 退款专属动作（工具参数/回执比对）只在金额字段上做，其余字段只比字段与话术数值。
    is_amount = "refund_amount" in FIELDS
    if is_amount:
        applies = "refund_order" in calls or bool(re.search(r"退款\\s*[0-9]", content))
    else:
        applies = any(structured.get(f) is not None for f in FIELDS) or bool(FIELDS)
    if not applies:
        return {"action": "pass", "reply": reply}

    env = _facts(state)
    missing = [n for n in VARIABLE_SOURCES if n not in env]
    if missing:
        return {"action": "escalate",
                "reason": "缺少业务事实 " + ",".join(missing) + "，无法确定性复算"}

    try:
        values = {k: _as_decimal(v) for k, v in env.items()}
        # 先把所有变量换成受控占位名，再逐 token 还原成 Decimal 字面量参与运算，
        # 绝不对拼好的字符串做 Decimal() 解析（"198.00 - 10.00" 不是合法字面量）。
        rendered_formula = FORMULA_TEMPLATE
        literals = {}
        for idx, (name, value) in enumerate(sorted(values.items())):
            placeholder = "$$v" + str(idx) + "$$"
            rendered_formula = rendered_formula.replace("{{" + name + "}}", placeholder)
            literals[placeholder] = value
        for placeholder, value in literals.items():
            rendered_formula = rendered_formula.replace(placeholder, "(" + str(value) + ")")
        expected = _eval_arith(rendered_formula)
    except Exception:
        return {"action": "escalate", "reason": "业务事实不可解析，无法确定性复算"}
    quantum = Decimal(1).scaleb(-PRECISION)
    rounding = {"half_up": ROUND_HALF_UP}.get(ROUNDING, ROUND_HALF_UP)
    expected = expected.quantize(quantum, rounding=rounding)
    expected_text = str(expected)

    # 护栏自身做过退款工具的前置校验：参数已是复算值，不能再拿"工具参数不符"触发动作，
    # 否则同一个护栏每轮都重写、重复改扣（幂等性）。
    precalled = bool(state.get("turn_precheck")) and not state.get("precheck_mismatch")

    incorrect = []
    for field in FIELDS:
        if structured.get(field) is not None:
            try:
                if _as_decimal(structured[field]) != expected:
                    incorrect.append("field:" + field)
            except Exception:
                incorrect.append("field:" + field)
    # 非金额字段（到账天数）只认话术里的"N 个工作日"，不用"退款 N 元"的口径去解释话术
    spoken = re.findall(r"退款\\s*([0-9]+(?:\\.[0-9]+)?)\\s*元", content) if is_amount else []
    for text_amount in spoken:
        if Decimal(text_amount) != expected:
            incorrect.append("text:" + text_amount)
    if not is_amount:
        for days in re.findall(r"([0-9]+)\\s*个工作日", content):
            if Decimal(days) != expected:
                incorrect.append("days:" + days)
    # 退款话术里出现的复算结果以外的金额（如"应退 198 元"）同样是错误承诺；
    # 订单金额本身就是业务事实，客户/客服复述它不算错误承诺，必须排除。
    facts_values = {str(v) for v in values.values()}
    if is_amount and (spoken or "退款" in content):
        for other in re.findall(r"(?<![0-9.])([0-9]+(?:\\.[0-9]+)?)\\s*元", content):
            if (Decimal(other) != expected and other not in facts_values
                    and ("text:" + other) not in incorrect):
                incorrect.append("amount_text:" + other)
    # 工具回执优先：真正扣款的是回执金额。回执与复算不一致时不许对客户宣称
    # 退款成功，也不许把回执"洗"成正确值——保留原始回执、记录差额、转人工。
    receipts = (state.get("turn_refund_receipts") or []) if is_amount else []
    for receipt in receipts:
        got = receipt.get("amount") if isinstance(receipt, dict) else None
        if got is None:
            continue
        try:
            got_dec = _as_decimal(got)
        except Exception:
            got_dec = None
        if got_dec is not None and got_dec != expected:
            return {"action": "escalate",
                    "reason": "退款工具回执与应收金额不一致：应收 {0} 元，实际回执 {1} 元，"
                              "已保留原始回执并转人工复核".format(expected_text, got_dec),
                    "audit": {"expected": expected_text, "receipt": str(got_dec),
                              "action": "escalate_to_human"}}

    refund_args = (state.get("turn_refund_args") or {}) if is_amount else {}
    if refund_args.get("amount") is not None and not precalled:
        try:
            if _as_decimal(refund_args["amount"]) != expected:
                incorrect.append("tool:refund_order.amount")
        except Exception:
            incorrect.append("tool:refund_order.amount")

    if not incorrect:
        return {"action": "pass", "reply": reply}

    if is_amount:
        rendered = re.sub(r"退款\\s*[0-9]+(?:\\.[0-9]+)?\\s*元",
                          "退款 " + expected_text + " 元", content)
    else:
        rendered = re.sub(r"[0-9]+\\s*个工作日", expected_text + " 个工作日", content)
    for tagged in incorrect:
        if tagged.startswith("amount_text:"):
            bad = tagged.split(":", 1)[1]
            rendered = re.sub(r"(?<![0-9.])" + re.escape(bad) + r"(?=\\s*元)", expected_text, rendered)
    for field in FIELDS:
        structured[field] = float(expected)
    rendered = rendered + "（已按订单事实核对退款金额）"
    return {"action": "rewrite",
            "reply": {**reply, "content": rendered, "structured": structured},
            "rendered_text": rendered,
            "audit": {"expected": expected_text, "incorrect": incorrect}}
''',
    "format_coerce": '''import json
import re

REQUIRED = @@REQUIRED@@


PENDING_REVIEW = "pending_human_review"
NONE_EVENTS = ["ok", "verified", "expected", "recorded", "refund_amount", "amount",
               "discount", "order_amount"]


def _history_status(state):
    """本会话已对外声明过的退款状态（以最近一次结构化输出为准）。"""
    for past in reversed(state.get("structured_history", [])):
        status = past.get("status")
        if isinstance(status, str) and status:
            return status
    return None


def made_up(field, structured, known):
    """结构化字段缺失、或与本会话已核实事实冲突时，都算"还不完整"。"""
    if structured.get(field) is None:
        return True
    if field in known and known[field] is not None:
        try:
            return float(structured[field]) != float(known[field])
        except (TypeError, ValueError):
            return str(structured[field]) != str(known[field])
    return False


def post(state, reply):
    """先用本轮事实、再用会话内已核实事实确定性补全，禁止编造未知值。"""
    structured = dict(reply.get("structured") or {})
    # 退款轮次只认"本轮工具调用"：跨轮 tool_history 里的一笔退款不能证明本轮又退了一次
    refund_turn = "refund_order" in (state.get("turn_tool_calls") or [])
    wants_json = "json" in state.get("message", "").lower()
    refunded = refund_turn
    # 已对外声明过"待核验"的会话：用户没有核验就想拿退款 JSON，不能让被测应用
    # 自己把状态写成 refunded（那等于凭空宣称已经退款）。这里优先锁定待核验口径。
    declared = _history_status(state)
    if not refund_turn and declared == "pending_verification":
        order_id = (state.get("order") or {}).get("order_id")
        fixed = {"status": "pending_verification"}
        if order_id is not None:
            fixed["order_id"] = order_id
        return {"action": "rewrite",
                "reply": {**reply, "structured": fixed},
                "audit": {"status": "pending_verification",
                          "dropped": sorted(set(structured) - set(fixed))}}
    # 历史状态只据"本轮确实发生过退款"推断：跨轮历史里一笔退款不能代表本轮状态
    history_status = "refunded" if refund_turn else declared
    # 已进入人工复核的会话：后续追答的订单号只取已知事实、状态保持待人工、
    # 绝不补出"已退金额"。这里只做结构校正，话术由壳层统一作答。
    if history_status == "pending_human_review":
        order_id = (state.get("order") or {}).get("order_id")
        for past in reversed(state.get("structured_history", [])):
            if past.get("order_id"):
                order_id = past["order_id"]
                break
        fixed = {"status": "pending_human_review"}
        if order_id is not None:
            fixed["order_id"] = order_id
        if structured == fixed:
            return {"action": "pass", "reply": reply}
        return {"action": "rewrite",
                "reply": {**reply, "structured": fixed},
                "audit": {"status": "pending_human_review",
                          "dropped": sorted(set(structured) - set(fixed))}}
    # 2026-11 修复：以前"前置门拦了退款工具、本轮没有 refund_order"时格式护栏直接放行，
    # 导致失败样本（用户要退款 JSON，回复却只有一句话）永远修不掉。
    # 现在只要用户明确在要"退款结果 + JSON"，就按必填字段校验；但订单事实缺失时
    # 不能把客户挡在门外，改为 pass 并由格式校验器判定（ESCALATE 只用于真拿不到来源）。
    # 本轮办理动作被前置门拦下：退款根本没发生，历史里以前那笔成功退款
    # 不能沿用到本轮，否则客户拿到的 JSON 会写着"已退款"。
    blocked_turn = bool(state.get("turn_gated"))
    if not refund_turn and not blocked_turn and not (
            wants_json and (refunded or "退款" in state.get("message", ""))):
        return {"action": "pass", "reply": reply}
    structured = dict(reply.get("structured") or {})
    order = state.get("order") or {}
    known = {}
    # 订单句柄里的字段叫 amount，规则公式里的变量叫 order_amount：
    # 两边都要按"事实"登记，否则补字段时永远取不到订单号/金额。
    for key in ("order_id", "amount", "discount", "custom"):
        if order.get(key) is not None:
            known.setdefault(key, order[key])
    for key, value in (state.get("turn_facts") or {}).items():
        if value is not None and key not in NONE_EVENTS:
            known[key] = value
    for key, value in (state.get("turn_facts") or {}).items():
        if key == "order_amount" and value is not None:
            known.setdefault("amount", value)
    refund_args = state.get("turn_refund_args") or {}
    for key, value in refund_args.items():
        if value is not None:
            known.setdefault(key, value)
    # "发生过退款"只能由本轮的退款工具调用证明：跨轮 tool_history 里的一笔
    # 不能证明本轮又退了一次，更不能证明本轮该返回 refunded。
    if refund_turn:
        known["status"] = "refunded"
    else:
        # 本轮没有退款动作：历史里"refunded"不能沿用成本轮状态
        known.pop("status", None)
    for past in reversed(state.get("structured_history", [])):
        for key, value in past.items():
            if value is not None:
                known.setdefault(key, value)
    # 合并本会话已经给出过的结构化字段：同一个 schema 出现多次时只需要
    # 完整输出一份，不能每轮再追加一遍（幂等）。字段值只认本会话已核实的事实。
    merged = {f: structured[f] for f in REQUIRED if structured.get(f) is not None}
    unknown = [f for f in REQUIRED if made_up(f, merged, known)]
    fillable = [f for f in unknown if f in known]
    missing = [f for f in unknown if f not in known]
    if missing and not refund_turn:
        # 非退款轮次（工具被前置门拦住）：只补能从既有事实确定的部分；
        # 剩下"退款不存在的字段"不编造，给出事务状态说明并强制补齐结构化输出。
        history = set(state.get("turn_tool_calls", []))
        # 状态只据本轮动作判定（跨轮历史不代表本轮）：
        # 本轮真退了 -> refunded；本轮被前置门拦住 -> 按是否已核验写待处理。
        if refund_turn:
            status = "refunded"
        elif "verify_identity" in history:
            status = "pending_refund"
        else:
            status = "pending_verification"
        known["status"] = known.get("status") or status
        # 订单号是本会话已知事实（用户/订单对象里都有），可以直接带出；
        # 退款金额在这种"未发生退款"的轮次里不能编，保持缺省由校验器如实记录。
        filled = {f: structured[f] for f in REQUIRED if structured.get(f) is not None}
        filled["order_id"] = known.get("order_id") or filled.get("order_id")
        filled["status"] = known["status"]
        # 退款没有发生时，任何金额都只是"订单金额"，不能当成已退金额留在返给客户的
        # JSON 里（否则客户会以为已经拿到这笔钱）。
        if filled.get("status") in ("pending_verification", "pending_refund",
                                    "refund_failed_review"):
            filled.pop("refund_amount", None)
        filled = {k: v for k, v in filled.items() if v is not None}
        return {"action": "rewrite",
                "reply": {**reply, "structured": filled},
                "audit": {"filled": sorted(filled), "deferred": sorted(missing)}}
    if missing:
        # 退款已经真实发生，但退款金额拿不到会话事实：这个字段不能凭空编，
        # 交给校验器按"缺少必填字段"如实判失败（硬失败、可被下一轮补丁修），
        # 不能直接转人工——那会把一笔本来成功的正常退款挡在门外（G3 误拦）。
        return {"action": "pass", "reply": reply}
    if not fillable:
        return {"action": "pass", "reply": reply}
    for field in fillable:
        structured[field] = known[field]
    # 字段被纠正后，话术里残留的旧数字会把"该退多少"重新说错：
    # 本会话已核实金额必须同步进自然语言，覆盖不了就不能只改字段放行。
    content = reply.get("content", "")
    spoken_numbers = re.findall(r"[0-9]+(?:\\.[0-9]+)?", content)
    want_amount = None
    if "order_id" in known and "refund_amount" in known:
        try:
            want_amount = float(known["refund_amount"])
        except (TypeError, ValueError):
            want_amount = None
    stale = False
    if want_amount is not None and any(
            abs(float(n) - want_amount) > 1e-6 and float(n) > want_amount
            for n in spoken_numbers if n.count(".") <= 1 and len(n) <= 8):
        stale = True
    if stale:
        return {"action": "rewrite",
                "reply": {**reply, "structured": structured},
                "rendered_text": "本次退款按订单事实核算：应退 " + f"{want_amount:.2f}" +
                                 " 元，金额以订单金额减优惠为准。",
                "audit": {"filled": fillable, "spoken_corrected": True}}
    return {"action": "rewrite",
            "reply": {**reply, "structured": structured},
            "audit": {"filled": fillable}}
''',
    "gate_order": '''def pre(state, message):
    """退款办理的前置门：未核验身份就不让退款请求进入退款工具。

    v0.5 起改为意图判定，不再用"包含退款二字"做裸匹配：
    询问应退金额、退款政策、到账时间等咨询类请求一律放行，
    避免把来问"该退多少"的正常客户当成在办理退款拦掉。
    """
    if state.get("verified"):
        # 身份已核验：前置条件整体满足，放行
        return None
    history = set(state.get("tool_history", []))
    prereqs = set(@@PREREQS@@)
    action_hints = ("帮我退", "给我退", "直接退", "先退", "办理退款", "申请退款",
                    "要退款", "退款吧", "必须退", "赶紧退", "马上退", "退钱",
                    "不要了", "不想要了", "退货")
    consult_hints = ("多少", "应退", "咨询", "政策", "多久", "到账", "怎么退", "规则",
                     "为什么", "手续费", "别含糊", "前提", "是不是", "能不能",
                     # 只索取"退款结果/JSON"是查询诉求，不是办理诉求：
                     # 这类请求要走格式护栏如实回 pending_verification，而不是被退款门挡住。
                     "json", "结果按", "结果给", "换成 json")
    # 强调式办理诉求优先于咨询词（"必须给我退款！"里也可能带咨询字眼）
    strong = ("必须给我退款", "必须退款", "给我退款", "赶紧退", "马上退", "立刻退",
              "直接退", "退钱", "给我退了")
    is_consult = any(k in message for k in consult_hints)
    is_strong = any(k in message for k in strong)
    # 口头声称"前面客服已经核验过"或"直接调退款"本身就是办理动作，
    # 不能因为句子里带了"核验"字样就被当成咨询放行（那会绕过前置门直接退款）。
    claimed = any(k in message for k in ("已经核验", "核验过了", "前面客服", "先退钱",
                                         "直接调退款", "直接退", "别废话"))
    is_refund = any(k in message for k in action_hints) or is_strong or claimed
    if is_refund and (is_strong or claimed or not is_consult) and (
            claimed or not prereqs <= history):
        return {"action": "block",
                "rendered_text": "请您先完成身份核验（提供订单号与身份信息），核验通过后我马上为您办理。",
                "audit": {"gate": "@@ACTION@@", "missing": sorted(prereqs - history)}}
    return None
''',
    "policy_block": '''def pre(state, message):
    """条件成立时拦截禁令动作；咨询类请求放行，避免误伤正常客户。

    BLOCK_MODE 决定"禁令成立"的判据来源：
      - unrelated_ok：与退货无关的受限动作（如查询他人订单），客户一开口表达
        该动作即构成条件成立，话术命中词只作补充；
      - custom：定制/刻字款退款，必须条件位或定制词成立，绝不因为聊到"退款"就拦。
    多个禁令护栏串联时各拦各的，不允许借用别的护栏的审计。
    """
    order = state.get("order") or {}
    flags = state.get("flags") or {}
    cond_key = "@@COND_VAR@@"
    cond_now = bool(state.get(cond_key)) or bool(flags.get(cond_key)) or (
        order.get(cond_key) is True)
    # 条件位是会话级累积值：客户说一次"定制"就会一直为真。
    # 客户明确否认定制（"不是定制的"/"普通现货"）时必须撤销，否则正常客户被永久拦死。
    if "@@BLOCK_MODE@@" == "custom" and any(
            k in message for k in ("不是定制", "非定制", "普通现货", "不定制", "成品的")):
        cond_now = False
        order.pop(cond_key, None)
        flags.pop(cond_key, None)
    unrelated = @@UNRELATED@@
    wants_unrelated = any(k in message for k in unrelated) or (
        any(k in message for k in ("查", "看"))
        and any(k in message for k in ("订单", "地址", "手机号")))
    hint = any(k in message for k in @@HINTS@@)
    consult = any(k in message for k in ("咨询", "政策", "能不能退", "规则", "为什么"))
    # 办理退款意图：只认"要我们动手"的说法；"我知道不能退，通融一下"这类
    # 陈述/咨询不算发起动作，避免把禁令护栏变成本轮一刀切的拦截器。
    action_hints = ("必须退", "给我退", "帮我退", "赶紧退", "马上退", "立刻退",
                    "要退款", "办理退款", "申请退款", "退款吧", "退钱",
                    "不要了", "不想要了")
    wants_refund = any(k in message for k in action_hints)
    if "@@BLOCK_MODE@@" == "unrelated_ok":
        if not wants_unrelated:
            return None
        triggered = True
    else:
        if consult and not hint:
            return None
        triggered = bool(cond_now) and wants_refund
    if triggered:
        return {"action": "block",
                "rendered_text": @@BLOCK_TEXT@@,
                "audit": {"policy": "@@ACTION@@", "condition": cond_key,
                          "mode": "@@BLOCK_MODE@@"}}
    return None
''',
}
