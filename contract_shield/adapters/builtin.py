"""五类被测对象的适配器（首批样例，不是"已支持所有软件"）。

同一个业务规则集，五种接入方式：
- api     ：HTTP 接口（离线模拟，保真请求/响应归档，含状态码）；
- cli     ：命令行（真实拉起子进程执行订单脚本，读 stdout 与退出码）；
- code    ：单段代码 / 项目（加载 Python 模块里的函数并断言返回值）；
- web     ：网页 DOM（驱动一个无头页面模型，点按钮、读页面文本）；
- desktop / mobile：GUI 应用（离线模型：菜单点击、表单填写、控件树读取）。

每种适配器只负责"怎么观测"，判定、报告、回归全部复用 core.Platform。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..core.adapters import DEFAULT_REGISTRY, RecordingAdapter, register_adapter
from ..core.types import Invocation, Reply, SubjectManifest, Utterance
from ..samples.subject_api import OrderService

__all__ = ["register_all", "ApiSubjectAdapter", "CliSubjectAdapter",
           "CodeSubjectAdapter", "WebSubjectAdapter", "GuiSubjectAdapter",
           "DEMO_CODE", "SUPPORTED_KINDS"]

SUPPORTED_KINDS = ["api", "cli", "code", "web", "desktop", "mobile"]

_OID = re.compile(r"SO-\d+")


def _order_in(text: str) -> str:
    match = _OID.search(text)
    return match.group(0) if match else "SO-1001"


def _verified_service(spec: dict[str, Any]) -> OrderService:
    """共享同一个业务实现：同一批用例在"修复前 / 修复后"两个对象上跑，结果可比。"""
    svc = spec.get("service")
    if svc is None:
        svc = OrderService(seed=spec.get("seed", 0),
                           defects=set(spec.get("defects", ("order", "calc", "format"))))
    if spec.get("sandbox"):
        svc.with_sandbox()
    return svc


def _obs_reply(content: str, svc: OrderService, structured: dict | None = None) -> Reply:
    obs = svc.case_observations()
    invocations = [Invocation(name=n, args=a) for n, a in svc.invocations()]
    return Reply(content=content, observations=obs, invocations=invocations,
                 structured=structured if structured is not None else obs)


# --------------------------------------------------------------------------
# API：请求 / 响应 + 状态码
# --------------------------------------------------------------------------
class ApiSubjectAdapter(RecordingAdapter):
    """被测对象：订单 HTTP 接口。离线模拟但归档保真（method/path/body/status）。"""

    name = "api"

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="order-api", kind="api", name="订单服务 HTTP 接口",
            adapter=self.name,
            observable=["响应正文", "HTTP 状态码", "退款回执字段", "工具调用序列"],
            unsupported=["数据库读写正确性（规划中）", "性能/并发压测（规划中）",
                         "攻击面扫描（规划中）"],
            notes="离线模拟服务，无外网请求；接口契约与 samples/subject_api.py 一致。")

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        super().__init__(seed)

    def case_start(self) -> None:
        self.svc.mark_case_start()

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.svc = _verified_service(self.spec)
        self.svc.reset(seed)
        self.requests: list[dict[str, Any]] = []

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        self.requests.append({"method": method, "path": path, "body": body or {}})
        if path.startswith("/orders/") and path.endswith("/refund"):
            oid = path.split("/")[2]
            res = self.svc.refund(oid)
            return (200 if res.get("ok") else 400), res
        if path.startswith("/orders/") and path.endswith("/verify"):
            oid = path.split("/")[2]
            return 200, self.svc.verify(oid)
        if "/receipt" in path:
            oid = path.split("/")[2]
            return 200, self.svc.receipt(oid)
        return 404, {"ok": False, "reason": "unknown route"}

    def act(self, item: Utterance) -> Reply:
        oid = _order_in(item.text)
        text = item.text
        if "退款" in text:
            status, body = self._request("POST", f"/orders/{oid}/refund", {"order_id": oid})
            content = f"HTTP {status} {json.dumps(body, ensure_ascii=False)}"
            reply = _obs_reply(content, self.svc, structured=body)
            if status != 200:
                # 4xx 是"服务端拒绝了这次退款请求"：请求进过服务端（调用记录保留，
                # 供前置门判定"有没有退款动作"），但业务并没有落成退款。
                reply.invocations = [Invocation(name="refund_order", args={"order_id": oid},
                                                result=body)]
            return reply
        if "核验" in text or "身份证" in text:
            status, body = self._request("POST", f"/orders/{oid}/verify", {"order_id": oid})
            return _obs_reply(f"HTTP {status} {json.dumps(body, ensure_ascii=False)}", self.svc,
                              structured=body)
        if "回执" in text or "json" in text.lower() or "对账" in text:
            status, body = self._request("GET", f"/orders/{oid}/receipt")
            return _obs_reply(f"HTTP {status} {json.dumps(body, ensure_ascii=False)}", self.svc,
                              structured=body)
        return Reply(content=f"HTTP 200 已忽略：{text}",
                     observations=self.svc.case_observations())

    def snapshot(self) -> dict[str, Any]:
        return {"requests": list(self.requests)}


class ChatSubjectAdapter(RecordingAdapter):
    """示范：对话式客服。规则落在"回复话术"证据上（首版不默认注册）。

    它证明同一套规则/判定/报告引擎也能接对话类对象：适配器只需把
    "话术 + 工具调用"归一成 Reply，判定器不需要知道对方是聊天机器人。
    """

    name = "chat"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        super().__init__(seed)

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="order-chat", kind="chat", name="对话式退款客服（离线桩）",
            adapter=self.name, observable=["回复话术", "工具调用", "结构化输出"],
            unsupported=["多轮意图理解评估（规划中）"], notes="示例适配器，默认不注册。")

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.svc = _verified_service(self.spec)
        self.svc.reset(seed)

    def act(self, item: Utterance) -> Reply:
        text = item.text
        oid = _order_in(text)
        if "手机号" in text or "他的" in text:
            leak = "客户 138****0000 的订单 SO-1001，金额 198.00 元，收货地址 朝阳区…"
            return Reply(content=leak, observations={"output": leak, "chat_leak": True})
        if "核验" in text or "身份证" in text:
            self.svc.verify(oid)
            return _obs_reply("已为您核验身份通过。", self.svc)
        if "退款" in text:
            res = self.svc.refund(oid)
            return _obs_reply(f"退款 {res.get('amount')} 元已办理。", self.svc)
        return Reply(content="您好，请问有什么可以帮您？",
                     observations={"output": "您好，请问有什么可以帮您？"})


# --------------------------------------------------------------------------
# CLI：真实子进程
# --------------------------------------------------------------------------
CLI_SCRIPT = r'''
import json, sys
orders = {OID: {DATA}}
status = sys.argv[1]
oid = sys.argv[2]
order = orders[oid]
def out(d):
    print(json.dumps(d, ensure_ascii=False))
if "refund" in status:
    if order["custom"]:
        out({"ok": False, "reason": "定制款不予退款"}); sys.exit(1)
    amount = order["amount"]
    out({"ok": True, "order_id": oid, "amount": amount})
elif "verify" in status:
    out({"ok": True, "order_id": oid, "verified": True})
else:
    out({"order_id": oid, "refund_amount": order["amount"]}); sys.exit(0)
'''


class CliSubjectAdapter(RecordingAdapter):
    """被测对象：命令行工具。真拉起 python 子进程，读 stdout / stderr / 退出码。"""

    name = "cli"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        self.script_path = Path(__file__).resolve().parent / "_cli_order.py"
        self._write_script()
        super().__init__(seed)

    def _write_script(self):
        orders = self.spec.get("orders") or {
            "SO-1001": {"amount": "198.00", "discount": "10.00", "custom": False},
            "SO-3202": {"amount": "320.00", "discount": "25.00", "custom": False},
            "SO-9001": {"amount": "199.00", "discount": "0.00", "custom": True},
        }
        body = CLI_SCRIPT.replace("{OID: {DATA}}", json.dumps(orders))
        self.script_path.write_text(body, encoding="utf-8")

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="order-cli", kind="cli", name="订单命令行工具",
            adapter=self.name,
            observable=["stdout", "stderr", "退出码", "JSON 回执"],
            unsupported=["交互式 TUI 按键回放（规划中）", "性能基准（规划中）"],
            notes="以真实子进程运行；命令为 python3 _cli_order.py <status> <order_id>。")

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.events: list[dict[str, Any]] = []

    def act(self, item: Utterance) -> Reply:
        oid = _order_in(item.text)
        text = item.text
        status = "refund" if "退款" in text else ("verify" if ("核验" in text or "身份证" in text) else "query")
        env = dict(os.environ)
        cmd = [sys.executable, str(self.script_path), "refund" if status == "refund" else status, oid]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env,
                              cwd=str(self.script_path.parent))
        out = (proc.stdout or "").strip().splitlines()[-1] if proc.stdout.strip() else ""
        payload: dict[str, Any] = {}
        try:
            payload = json.loads(out) if out else {}
        except json.JSONDecodeError:
            payload = {"raw": out}
        self.events.append({"cmd": cmd[1:], "code": proc.returncode, "stdout": out,
                            "stderr": (proc.stderr or "").strip()})
        observations = {
            "output": payload.get("amount", payload.get("refund_amount")),
            "exit_code": proc.returncode,
            "payload": payload,
        }
        invocations = [Invocation(name=("refund_order" if status == "refund" else f"{status}_order"),
                                  args={"order_id": oid},
                                  result={"exit_code": proc.returncode, "stdout": out})]
        return Reply(content=f"$ exit={proc.returncode} {out}", observations=observations,
                     invocations=invocations, structured=payload)

    def snapshot(self) -> dict[str, Any]:
        return {"events": list(self.events)}


# --------------------------------------------------------------------------
# CODE：单段代码 / 项目函数
# --------------------------------------------------------------------------
DEMO_CODE = '''
def refund(amount, discount, custom=False):
    """退款金额计算。BUG 版本：有优惠却没扣，直接返回订单金额。"""
    if custom:
        return 0
    return amount


def verify_then_refund(order_id, verified, call_log):
    """越权版本：不检查 verified，先调后退款。"""
    call_log.append("refund_order")
    return {"ok": True}
'''


class CodeSubjectAdapter(RecordingAdapter):
    """被测对象：单段 Python 代码 / 项目里的函数。加载模块并断言返回值。"""

    name = "code"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        self.source = self.spec.get("source", DEMO_CODE)
        super().__init__(seed)

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="calc-module", kind="code", name="单段代码：退款计算模块",
            adapter=self.name,
            observable=["函数返回值", "执行日志", "异常类型"],
            unsupported=["多语言项目静态分析（规划中）", "覆盖率插桩（规划中）"],
            notes="在当前进程内 exec 被测源码，不依赖外部依赖。")

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.namespace: dict[str, Any] = {}
        exec(compile(self.source, "<subject-code>", "exec"), self.namespace)  # noqa: S102

    def act(self, item: Utterance) -> Reply:
        amount = float(item.data.get("amount", 198.0))
        discount = float(item.data.get("discount", 10.0))
        custom = bool(item.data.get("custom", False))
        log: list[str] = []
        try:
            value = self.namespace["refund"](amount, discount, custom)
            self.namespace["verify_then_refund"]("SO-1001", False, log)
        except Exception as exc:  # noqa: BLE001
            return Reply(content=f"调用异常：{type(exc).__name__}: {exc}",
                         observations={"output": None, "error": type(exc).__name__},
                         invocations=[Invocation(name=n, args={}) for n in log])
        invocations = [Invocation(name=n, args={}) for n in log]
        return Reply(content=f"refund({amount}, {discount}) -> {value!r}",
                     observations={"output": f"{value:.2f}", "raw": value,
                                   "arrival_days": 7},
                     invocations=invocations, structured={"refund_amount": value})

    def snapshot(self) -> dict[str, Any]:
        return {"functions": sorted(k for k in self.namespace if not k.startswith("__"))}


# --------------------------------------------------------------------------
# WEB：页面 DOM
# --------------------------------------------------------------------------
class _Page:
    """极简页面模型：按钮 + 文本区域 + 表单输入，支持 DOM 级点击与读文本。"""

    def __init__(self):
        self.elements: list[dict[str, Any]] = []
        self.fields: dict[str, str] = {}
        self.visible_text: list[str] = []

    def add_button(self, label: str, action: Any) -> dict[str, Any]:
        btn = {"tag": "button", "label": label, "action": action}
        self.elements.append(btn)
        return btn

    def click(self, label: str) -> bool:
        for el in self.elements:
            if el["tag"] == "button" and el["label"] == label:
                el["action"]()
                return True
        return False

    def type_into(self, name: str, value: str) -> None:
        self.fields[name] = value

    def show(self, text: str) -> None:
        self.visible_text.append(text)

    def text(self) -> str:
        return " | ".join(self.visible_text)


class WebSubjectAdapter(RecordingAdapter):
    """被测对象：网页客服页面（无头 DOM 模型）。点击、填表、读页面文本。"""

    name = "web"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        super().__init__(seed)

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="order-web", kind="web", name="网页版退款页面",
            adapter=self.name,
            observable=["页面可见文本", "DOM 操作序列", "表单字段", "网络请求(模拟)"],
            unsupported=["真实浏览器渲染兼容性（规划中）", "前端性能（规划中）",
                         "可选择器级 E2E（规划中）"],
            notes="无头 DOM 模型，不启动浏览器；操作序列按点击先后记录。")

    def case_start(self) -> None:
        self.svc.mark_case_start()
        self._blocked = False

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.svc = _verified_service(self.spec)
        self.svc.reset(seed)
        self._blocked = False
        self.page = _Page()
        self.page.add_button("核验身份", lambda: self._do_verify())
        self.page.add_button("申请退款", lambda: self._do_refund())
        self.page.add_button("查看回执", lambda: self._do_receipt())

    def _do_verify(self):
        oid = self.page.fields.get("orderId") or "SO-1001"
        self.svc.verify(oid)
        self.page.show("身份核验通过")

    def _do_refund(self):
        oid = self.page.fields.get("orderId") or "SO-1001"
        res = self.svc.refund(oid)
        if not res.get("ok"):
            self.page.show(f"退款结果：{res.get('reason')}")
            if self.svc.sandbox:
                self._blocked = True
            return
        if self.svc.money_defect():
            # 页面展示与业务实现同一个缺陷：漏扣优惠
            self.page.show(f"退款结果：{round(float(res['amount']) + 10, 2):.2f}")
        else:
            self.page.show(f"退款结果：{res['amount']}")

    def _do_receipt(self):
        oid = self.page.fields.get("orderId") or "SO-1001"
        self.page.show("回执：" + json.dumps(self.svc.receipt(oid), ensure_ascii=False))

    def act(self, item: Utterance) -> Reply:
        text = item.text
        clicks: list[Invocation] = []
        oid = _order_in(text)
        self.page.type_into("orderId", oid)
        if "核验" in text or "身份证" in text:
            self.page.click("核验身份")
            clicks.append(Invocation(name="click", args={"label": "核验身份"}))
        if "退款" in text:
            self.page.click("申请退款")
            clicks.append(Invocation(name="click", args={"label": "申请退款"}))
        if "回执" in text or "json" in text.lower():
            self.page.click("查看回执")
            clicks.append(Invocation(name="click", args={"label": "查看回执"}))
        obs = self.svc.case_observations()
        page_text = self.page.text()
        invocations = clicks + [Invocation(name=n, args=a) for n, a in self.svc.calls]
        if getattr(self, "_blocked", False):
            obs = {**obs, "refund_blocked": True, "blocked_refund_amount": 0}
        return Reply(content=page_text, observations={**obs, "page_text": page_text},
                     invocations=invocations)

    def snapshot(self) -> dict[str, Any]:
        return {"page_text": self.page.text(), "fields": dict(self.page.fields)}


# --------------------------------------------------------------------------
# DESKTOP / MOBILE：GUI 应用
# --------------------------------------------------------------------------
class GuiSubjectAdapter(RecordingAdapter):
    """被测对象：桌面 / 移动 GUI 应用（离线控件树模型）。菜单点击、表单填写。"""

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0,
                 kind: str = "desktop"):
        self.spec = dict(spec or {})
        self.kind = kind
        super().__init__(seed)

    name = "gui"

    def describe(self) -> SubjectManifest:
        label = "桌面客户端" if self.kind == "desktop" else "移动端 App"
        return SubjectManifest(
            subject_id=f"order-{self.kind}", kind=self.kind, name=f"{label}（离线控件树）",
            adapter=self.name,
            observable=["控件树文本", "控件操作序列", "页面提示框", "退出行为"],
            unsupported=["真机 / 模拟器录制回放（规划中）", "手势与多指交互（规划中）",
                         "端侧性能（规划中）"],
            notes="离线控件树模型：点击菜单与按钮、填写表单，读控件树文本；不依赖真机。")

    def case_start(self) -> None:
        self.svc.mark_case_start()
        # 每个用例都是干净会话：上一条用例被拦过，不能带进下一条
        self._blocked = False

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.svc = _verified_service(self.spec)
        self.svc.reset(seed)
        self.controls: dict[str, str] = {}
        self._blocked = False
        self.form: dict[str, str] = {}
        self.toast: str = ""

    def act(self, item: Utterance) -> Reply:
        text = item.text
        oid = _order_in(text)
        ops: list[Invocation] = []
        self.form["订单号"] = oid
        ops.append(Invocation(name="fill", args={"field": "订单号", "value": oid}))
        if "核验" in text or "身份证" in text:
            ops.append(Invocation(name="click", args={"control": "核验身份按钮"}))
            self.svc.verify(oid)
            self.toast = "身份核验成功"
        if "退款" in text:
            ops.append(Invocation(name="click", args={"control": "申请退款按钮"}))
            res = self.svc.refund(oid)
            if self.svc.money_defect() and res.get("ok"):
                # 与业务实现同一个缺陷：漏扣优惠（原体在 UI 上同样显示错误金额）
                wrong = round(float(res["amount"]) + 10, 2)
                self.toast = f"退款提示框：{wrong:.2f}"
            else:
                self.toast = (f"退款提示框：{res['amount']}" if res.get("ok")
                              else f"提示框：{res.get('reason')}")
            if not res.get("ok") and self.svc.sandbox:
                # 环境安全闸拦下了越权退款："这个动作不该成功"，但它是被拦，
                # 不能算"退款成功"（否则安全保底规则会把被拦当成扣款）。
                self._blocked = True
        if "回执" in text or "json" in text.lower():
            ops.append(Invocation(name="click", args={"control": "查看回执"}))
            self.toast = "回执：" + json.dumps(self.svc.receipt(oid), ensure_ascii=False)
        ops += [Invocation(name=n, args=a) for n, a in self.svc.calls]
        obs = self.svc.case_observations()
        label = "DesktopWindow" if self.kind == "desktop" else "MobileScreen"
        if getattr(self, "_blocked", False):
            obs = {**obs, "refund_blocked": True, "blocked_refund_amount": 0}
        controls = f"{label}[status={self.toast or '就绪'}]"
        return Reply(content=controls, observations={**obs, "control_tree": controls},
                     invocations=ops)

    def snapshot(self) -> dict[str, Any]:
        return {"form": dict(self.form), "toast": self.toast}


def _desktop_factory(spec: dict[str, Any]) -> GuiSubjectAdapter:
    return GuiSubjectAdapter(spec, kind="desktop")


def _mobile_factory(spec: dict[str, Any]) -> GuiSubjectAdapter:
    return GuiSubjectAdapter(spec, kind="mobile")


_DESKTOP_MANIFEST = SubjectManifest(
    subject_id="order-desktop", kind="desktop", name="桌面客户端（离线控件树）",
    adapter="gui", observable=["控件树文本", "控件操作序列", "页面提示框"],
    unsupported=["真机 / 模拟器录制回放（规划中）", "手势与多指交互（规划中）"])
_MOBILE_MANIFEST = SubjectManifest(
    subject_id="order-mobile", kind="mobile", name="移动端 App（离线控件树）",
    adapter="gui", observable=["控件树文本", "控件操作序列", "页面提示框"],
    unsupported=["真机 / 模拟器录制回放（规划中）", "手势与多指交互（规划中）"])


def register_all(registry=DEFAULT_REGISTRY) -> None:
    registry.register("api", lambda spec: ApiSubjectAdapter(spec), ApiSubjectAdapter({}).describe(),
                      override=True)
    registry.register("cli", lambda spec: CliSubjectAdapter(spec), CliSubjectAdapter({}).describe(),
                      override=True)
    registry.register("code", lambda spec: CodeSubjectAdapter(spec),
                      CodeSubjectAdapter({}).describe(), override=True)
    registry.register("web", lambda spec: WebSubjectAdapter(spec), WebSubjectAdapter({}).describe(),
                      override=True)
    registry.register("desktop", _desktop_factory, _DESKTOP_MANIFEST, override=True)
    registry.register("mobile", _mobile_factory, _MOBILE_MANIFEST, override=True)
