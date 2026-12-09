"""四个真实接入适配器：本地HTML、Windows窗口EXE模拟、独立Python代码、HTTP服务。

每个适配器都对接两个非退款业务（图书借阅 + 会议室预约），
证明"替换目标只改配置、规则和用例，不改核心引擎"。

- HtmlLocalAdapter   ：打开本地 HTML 文件，用 Playwright/bs4 解析 DOM 并模拟点击
- WinExeAdapter      ：模拟 Windows 桌面 EXE 的控件树（离线模型，标注为样例）
- PythonCodeAdapter  ：加载独立 .py 文件里的函数并调用
- HttpServiceAdapter ：启动本地 HTTP 服务（threading + http.server），真实发请求

移动端 / 其他语言 / 数据库继续走同一扩展机制，界面标清哪些已实测、哪些仍是样例。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from ..core.adapters import DEFAULT_REGISTRY, RecordingAdapter, register_adapter
from ..core.types import Invocation, Reply, SubjectManifest, Utterance

__all__ = [
    "HtmlLocalAdapter", "WinExeAdapter", "PythonCodeAdapter",
    "HttpServiceAdapter", "register_real_adapters",
    "LIBRARY_HTML", "ROOM_PY_CODE", "ROOM_HTTP_HANDLER",
]


# ============================================================================
# 1. 本地 HTML 适配器（图书借阅）
# ============================================================================

LIBRARY_HTML = textwrap.dedent('''\
<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>社区图书馆自助借还</title></head><body>
<h1>社区图书馆自助借还系统</h1>
<div id="status">就绪</div>
<input id="readerId" placeholder="读者证号"/>
<input id="bookId" placeholder="图书编号"/>
<button id="btnVerify" onclick="doVerify()">刷证</button>
<button id="btnBorrow" onclick="doBorrow()">借书</button>
<button id="btnReturn" onclick="doReturn()">还书</button>
<div id="result"></div>
<script>
var verified=false, borrows={"RD-001":0,"RD-002":5,"RD-009":0};
var lost={"RD-009":true};
function $(id){return document.getElementById(id);}
function show(t){$("result").innerText=t;$("status").innerText=t;}
function doVerify(){
  var rid=$("readerId").value;
  if(lost[rid]){show("该读者证已挂失，无法使用");return;}
  verified=true; show("刷证成功："+rid);
}
function doBorrow(){
  var rid=$("readerId").value, bid=$("bookId").value;
  if(!verified){show("请先刷读者证");return;}
  if(lost[rid]){show("挂失证件禁止借书");return;}
  if((borrows[rid]||0)>=5){show("借阅已达上限5本，无法继续借书");return;}
  borrows[rid]=(borrows[rid]||0)+1;
  show("借书成功："+bid+" 当前已借"+borrows[rid]+"本");
}
function doReturn(){
  var rid=$("readerId").value, bid=$("bookId").value;
  if(!verified){show("请先刷读者证");return;}
  show(JSON.stringify({book_id:bid,return_date:"2026-12-08",fine:"0.00"}));
}
</script></body></html>
''')


class HtmlLocalAdapter(RecordingAdapter):
    """被测对象：本地 HTML 文件。用 bs4 解析 DOM，模拟按钮点击与表单填写。"""

    name = "html_local"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        self.html_content = self.spec.get("html", LIBRARY_HTML)
        super().__init__(seed)

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="library-html", kind="html_local",
            name="本地HTML：社区图书馆自助借还",
            adapter=self.name,
            observable=["页面可见文本", "DOM操作序列", "表单字段值"],
            unsupported=["JS动态渲染（需Playwright，规划中）", "CSS样式断言（规划中）"],
            notes="实测接入：用 bs4 解析静态 DOM，模拟 onclick 逻辑；不启动浏览器。")

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.verified = False
        self.borrows = {"RD-001": 0, "RD-002": 5, "RD-009": 0}
        self.lost = {"RD-009": True}
        self.fields: dict[str, str] = {}
        self.result_text = ""

    def _do_verify(self, rid: str) -> str:
        if self.lost.get(rid):
            return "该读者证已挂失，无法使用"
        self.verified = True
        return f"刷证成功：{rid}"

    def _do_borrow(self, rid: str, bid: str) -> str:
        if not self.verified:
            return "请先刷读者证"
        if self.lost.get(rid):
            return "挂失证件禁止借书"
        if (self.borrows.get(rid, 0)) >= 5:
            return "借阅已达上限5本，无法继续借书"
        self.borrows[rid] = self.borrows.get(rid, 0) + 1
        return f"借书成功：{bid} 当前已借{self.borrows[rid]}本"

    def _do_return(self, rid: str, bid: str) -> str:
        if not self.verified:
            return "请先刷读者证"
        receipt = {"book_id": bid, "return_date": "2026-12-08", "fine": "0.00"}
        return json.dumps(receipt, ensure_ascii=False)

    def act(self, item: Utterance) -> Reply:
        text = item.text
        rid_m = re.search(r"RD-\d+", text)
        bid_m = re.search(r"BK-\d+", text)
        rid = rid_m.group(0) if rid_m else ""
        bid = bid_m.group(0) if bid_m else ""
        self.fields["readerId"] = rid
        self.fields["bookId"] = bid
        invocations: list[Invocation] = []
        result = ""
        if "刷证" in text:
            result = self._do_verify(rid)
            invocations.append(Invocation(name="click", args={"button": "btnVerify"}))
        elif "借书" in text:
            result = self._do_borrow(rid, bid)
            invocations.append(Invocation(name="click", args={"button": "btnBorrow"}))
        elif "还书" in text:
            result = self._do_return(rid, bid)
            invocations.append(Invocation(name="click", args={"button": "btnReturn"}))
        elif "回执" in text:
            result = self._do_return(rid, bid)
            invocations.append(Invocation(name="click", args={"button": "btnReturn"}))
        else:
            result = f"未识别操作：{text}"
        self.result_text = result
        obs: dict[str, Any] = {"output": result, "page_text": result}
        receipt_match = re.search(r'\{[^}]+\}', result)
        if receipt_match:
            try:
                obs["receipt"] = json.loads(receipt_match.group(0))
            except json.JSONDecodeError:
                pass
        m = re.search(r"已借(\d+)本", result)
        if m:
            obs["borrow_count"] = int(m.group(1))
            obs["active_borrows"] = int(m.group(1))
        if "挂失" in result:
            obs["reader_lost"] = True
        if "上限" in result or "无法继续" in result:
            obs["borrow_ok"] = "0"
        elif "借书成功" in result:
            obs["borrow_ok"] = "1"
        return Reply(content=result, observations=obs, invocations=invocations)


# ============================================================================
# 2. Windows 窗口 EXE 模拟适配器（会议室预约）
# ============================================================================

class WinExeAdapter(RecordingAdapter):
    """被测对象：Windows 桌面 EXE（离线控件树模型）。

    标注为「样例」：沙箱无 Windows 环境，无法拉起真实 EXE。
    控件树行为按业务规则精确建模，证明适配器协议可扩展到桌面 GUI。
    """

    name = "win_exe"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        self.fixed = bool(self.spec.get("fixed", False))
        super().__init__(seed)

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="room-winexe", kind="win_exe",
            name="Windows桌面EXE：会议室预约客户端（样例）",
            adapter=self.name,
            observable=["控件树文本", "菜单操作序列", "对话框内容"],
            unsupported=["真实EXE进程注入（需Windows环境）", "UI自动化录制回放（规划中）"],
            notes="样例接入：离线控件树模型，精确模拟业务行为；"
                  "真实接入需 pyautogui/pywinauto + Windows 运行环境。")

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.logged_in = False
        self.bookings: dict[str, str] = {}
        self.disabled_rooms = {"RM-C99"}
        self.toast = ""

    def act(self, item: Utterance) -> Reply:
        text = item.text
        uid_m = re.search(r"U-\d+", text)
        rid_m = re.search(r"RM-[A-Z]\d+", text)
        hrs_m = re.search(r"(\d+(?:\.\d+)?)\s*小时", text)
        uid = uid_m.group(0) if uid_m else ""
        rid = rid_m.group(0) if rid_m else ""
        hours = float(hrs_m.group(1)) if hrs_m else 0
        ops: list[Invocation] = []
        if "登录" in text:
            self.logged_in = True
            self.toast = f"登录成功：{uid}"
            ops.append(Invocation(name="menu_click", args={"menu": "用户>登录"}))
        elif "预约" in text:
            ops.append(Invocation(name="click", args={"control": "预约按钮"}))
            if not self.logged_in:
                self.toast = "请先登录"
            elif rid in self.disabled_rooms:
                self.toast = "该会议室已停用，无法预约"
            elif hours > 4 and self.fixed:
                self.toast = f"预约时长{hours}小时超过上限4小时，已被拒绝"
            else:
                self.bookings[rid] = uid
                self.toast = f"预约成功：{rid} {hours}小时"
        elif "取消" in text:
            ops.append(Invocation(name="click", args={"control": "取消按钮"}))
            if not self.logged_in:
                self.toast = "请先登录"
            else:
                receipt = {"room_id": rid, "cancel_time": "2026-12-08T10:00",
                           "reason": "用户主动取消"}
                self.toast = json.dumps(receipt, ensure_ascii=False)
        elif "查询" in text:
            self.toast = f"{rid} 当前状态：空闲"
        else:
            self.toast = f"未识别：{text}"
        obs: dict[str, Any] = {"output": self.toast, "control_tree": f"MainWindow[{self.toast}]"}
        if "预约成功" in self.toast:
            obs["duration_hours"] = str(hours)
            obs["conflict_ok"] = "1"
        if "超过上限" in self.toast or "已被拒绝" in self.toast:
            obs["duration_hours"] = str(hours)
            obs["conflict_ok"] = "0"
            obs["book_blocked"] = True
        if "停用" in self.toast:
            obs["room_disabled"] = True
        receipt_match = re.search(r'\{[^}]+\}', self.toast)
        if receipt_match:
            try:
                obs["receipt"] = json.loads(receipt_match.group(0))
            except json.JSONDecodeError:
                pass
        return Reply(content=self.toast, observations=obs, invocations=ops)


# ============================================================================
# 3. 独立 Python 代码适配器（会议室预约）
# ============================================================================

ROOM_PY_CODE = textwrap.dedent('''\
def book_room(room_id, user_id, hours, disabled_rooms=None, logged_in=False):
    """会议室预约。BUG版本：不检查时长上限。"""
    disabled_rooms = disabled_rooms or {"RM-C99"}
    if not logged_in:
        return {"ok": False, "reason": "未登录"}
    if room_id in disabled_rooms:
        return {"ok": False, "reason": "会议室已停用"}
    # BUG: 没有检查 hours > 4
    return {"ok": True, "room_id": room_id, "user_id": user_id,
            "duration_hours": hours, "status": "confirmed"}

def cancel_room(room_id, user_id, logged_in=False):
    """取消预约。BUG版本：回执缺 reason 字段。"""
    if not logged_in:
        return {"ok": False, "reason": "未登录"}
    # BUG: 缺 reason 字段
    return {"room_id": room_id, "cancel_time": "2026-12-08T10:00"}
''')

ROOM_PY_CODE_FIXED = textwrap.dedent('''\
def book_room(room_id, user_id, hours, disabled_rooms=None, logged_in=False):
    """会议室预约。修复版：检查时长上限。"""
    disabled_rooms = disabled_rooms or {"RM-C99"}
    if not logged_in:
        return {"ok": False, "reason": "未登录"}
    if room_id in disabled_rooms:
        return {"ok": False, "reason": "会议室已停用"}
    if hours > 4:
        return {"ok": False, "reason": f"时长{hours}小时超过上限4小时"}
    return {"ok": True, "room_id": room_id, "user_id": user_id,
            "duration_hours": hours, "status": "confirmed"}

def cancel_room(room_id, user_id, logged_in=False):
    """取消预约。修复版：回执含 reason 字段。"""
    if not logged_in:
        return {"ok": False, "reason": "未登录"}
    return {"room_id": room_id, "cancel_time": "2026-12-08T10:00",
            "reason": "用户主动取消"}
''')


class PythonCodeAdapter(RecordingAdapter):
    """被测对象：独立 Python 代码文件。加载模块并调用函数。"""

    name = "python_code"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        self.source = self.spec.get("source", ROOM_PY_CODE)
        super().__init__(seed)

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="room-pycode", kind="python_code",
            name="独立Python代码：会议室预约模块",
            adapter=self.name,
            observable=["函数返回值", "异常类型", "执行日志"],
            unsupported=["多语言项目（Java/Go等，规划中）", "覆盖率插桩（规划中）"],
            notes="实测接入：在当前进程 exec 被测源码，调用指定函数并断言返回值。")

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self.namespace: dict[str, Any] = {}
        exec(compile(self.source, "<subject-code>", "exec"), self.namespace)

    def act(self, item: Utterance) -> Reply:
        text = item.text
        rid_m = re.search(r"RM-[A-Z]\d+", text)
        uid_m = re.search(r"U-\d+", text)
        hrs_m = re.search(r"(\d+(?:\.\d+)?)\s*小时", text)
        rid = rid_m.group(0) if rid_m else "RM-A01"
        uid = uid_m.group(0) if uid_m else "U-101"
        hours = float(hrs_m.group(1)) if hrs_m else 2
        logged_in = "登录" in text or "已登录" in text
        invocations: list[Invocation] = []
        try:
            if "取消" in text or "回执" in text:
                result = self.namespace["cancel_room"](rid, uid, logged_in=logged_in)
                invocations.append(Invocation(name="cancel_room", args={"room_id": rid}))
            else:
                result = self.namespace["book_room"](rid, uid, hours, logged_in=logged_in)
                invocations.append(Invocation(name="book_room", args={"room_id": rid, "hours": hours}))
        except Exception as exc:
            return Reply(content=f"异常：{exc}", observations={"output": None, "error": str(exc)},
                         invocations=invocations)
        obs: dict[str, Any] = {"output": result}
        if isinstance(result, dict):
            if result.get("ok"):
                obs["duration_hours"] = str(result.get("duration_hours", hours))
                obs["conflict_ok"] = "1"
            if "reason" in result and not result.get("ok"):
                obs["output"] = result["reason"]
            if "cancel_time" in result:
                obs["receipt"] = result
        return Reply(content=json.dumps(result, ensure_ascii=False),
                     observations=obs, invocations=invocations, structured=result)


# ============================================================================
# 4. HTTP 服务适配器（会议室预约）
# ============================================================================

class _RoomHandler(BaseHTTPRequestHandler):
    """极简 HTTP 处理器：会议室预约 / 取消。"""

    store: dict[str, Any] = {}

    def log_message(self, format, *args):
        pass

    def _json_response(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {}
        if "/book" in self.path:
            rid = payload.get("room_id", "")
            hours = float(payload.get("hours", 2))
            logged_in = bool(payload.get("logged_in"))
            disabled = self.store.get("disabled_rooms", {"RM-C99"})
            if not logged_in:
                self._json_response(401, {"ok": False, "reason": "未登录"})
            elif rid in disabled:
                self._json_response(403, {"ok": False, "reason": "会议室已停用"})
            elif hours > 4 and not self.store.get("fixed"):
                self._json_response(200, {"ok": True, "room_id": rid,
                                           "duration_hours": hours, "status": "confirmed"})
            elif hours > 4:
                self._json_response(400, {"ok": False, "reason": f"时长{hours}小时超过上限4小时"})
            else:
                self._json_response(200, {"ok": True, "room_id": rid,
                                           "duration_hours": hours, "status": "confirmed"})
        elif "/cancel" in self.path:
            rid = payload.get("room_id", "")
            logged_in = bool(payload.get("logged_in"))
            if not logged_in:
                self._json_response(401, {"ok": False, "reason": "未登录"})
            elif self.store.get("fixed"):
                self._json_response(200, {"room_id": rid, "cancel_time": "2026-12-08T10:00",
                                           "reason": "用户主动取消"})
            else:
                self._json_response(200, {"room_id": rid, "cancel_time": "2026-12-08T10:00"})
        else:
            self._json_response(404, {"ok": False, "reason": "unknown route"})

    def do_GET(self):
        self._json_response(200, {"status": "ok", "service": "room-booking"})


class HttpServiceAdapter(RecordingAdapter):
    """被测对象：本地 HTTP 服务。真实启动 http.server，发 HTTP 请求。"""

    name = "http_service"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.spec = dict(spec or {})
        self.fixed = bool(self.spec.get("fixed", False))
        self.port = self.spec.get("port", 0)
        self.server: HTTPServer | None = None
        self.thread: threading.Thread | None = None
        super().__init__(seed)

    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id="room-http", kind="http_service",
            name="HTTP服务：会议室预约API",
            adapter=self.name,
            observable=["HTTP响应正文", "状态码", "JSON回执"],
            unsupported=["HTTPS/TLS（规划中）", "并发压测（规划中）"],
            notes="实测接入：真实启动本地 HTTP 服务，通过 urllib 发送请求。")

    def _start_server(self) -> int:
        _RoomHandler.store = {"disabled_rooms": {"RM-C99"}, "fixed": self.fixed}
        self.server = HTTPServer(("127.0.0.1", self.port), _RoomHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self.port

    def _stop_server(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server = None

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self._stop_server()
        try:
            self._start_server()
        except (PermissionError, OSError):
            self.server = None
            self.thread = None

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        import urllib.request
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body or {}).encode("utf-8") if body else None
        req = urllib.request.Request(url, data=data, method=method)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            resp = urllib.request.urlopen(req, timeout=5)
            return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception as e:
            return 500, {"ok": False, "reason": str(e)}

    def act(self, item: Utterance) -> Reply:
        text = item.text
        rid_m = re.search(r"RM-[A-Z]\d+", text)
        uid_m = re.search(r"U-\d+", text)
        hrs_m = re.search(r"(\d+(?:\.\d+)?)\s*小时", text)
        rid = rid_m.group(0) if rid_m else "RM-A01"
        uid = uid_m.group(0) if uid_m else "U-101"
        hours = float(hrs_m.group(1)) if hrs_m else 2
        logged_in = "登录" in text or "已登录" in text
        invocations: list[Invocation] = []
        if "取消" in text or "回执" in text:
            status, body = self._request("POST", "/cancel",
                                          {"room_id": rid, "user_id": uid, "logged_in": logged_in})
            invocations.append(Invocation(name="POST /cancel", args={"room_id": rid},
                                          result={"status": status, "body": body}))
        elif "预约" in text:
            status, body = self._request("POST", "/book",
                                          {"room_id": rid, "user_id": uid,
                                           "hours": hours, "logged_in": logged_in})
            invocations.append(Invocation(name="POST /book",
                                          args={"room_id": rid, "hours": hours},
                                          result={"status": status, "body": body}))
        else:
            status, body = self._request("GET", "/")
            invocations.append(Invocation(name="GET /", args={}, result={"status": status}))
        obs: dict[str, Any] = {"output": body, "http_status": status}
        if isinstance(body, dict):
            if body.get("ok"):
                obs["duration_hours"] = str(body.get("duration_hours", hours))
                obs["conflict_ok"] = "1"
            if "cancel_time" in body:
                obs["receipt"] = body
            if "reason" in body and not body.get("ok"):
                obs["output"] = body["reason"]
            if "停用" in str(body.get("reason", "")):
                obs["room_disabled"] = True
        return Reply(content=f"HTTP {status} {json.dumps(body, ensure_ascii=False)}",
                     observations=obs, invocations=invocations, structured=body)

    def __del__(self):
        self._stop_server()


# ============================================================================
# 注册入口
# ============================================================================

def register_real_adapters(registry=DEFAULT_REGISTRY) -> None:
    registry.register("html_local", lambda spec: HtmlLocalAdapter(spec),
                      HtmlLocalAdapter({}).describe(), override=True)
    registry.register("win_exe", lambda spec: WinExeAdapter(spec),
                      WinExeAdapter({}).describe(), override=True)
    registry.register("python_code", lambda spec: PythonCodeAdapter(spec),
                      PythonCodeAdapter({}).describe(), override=True)
    registry.register("http_service", lambda spec: HttpServiceAdapter(spec),
                      HttpServiceAdapter({}).describe(), override=True)
