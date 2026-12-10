"""四类真实接入目标，操作/控件/函数/请求全部由目标 YAML 配置驱动。

- html_local   ：打开配置里的 HTML 文件，按配置的选器填表、点按钮、读结果。
                 优先 Playwright（真实浏览器）；没有内核时退到 Node 全局 DOM 执行，
                 页面 <script> 与 onclick 都是真实执行的，不是模拟返回值。
- win_exe      ：Windows 窗口 EXE。配置给出控件映射；沙箱无 Windows 时执行
                 配置里的控件树模型（标记为样例，不是真实进程注入）。
- python_code  ：加载配置指定的 .py 文件，调用配置里的函数名与入参模板。
- http_service ：启动配置指定的服务模块（真实 HTTP 进程内服务），按配置发请求。

所有目标都只产出统一 Observation（输出 / 动作 / 回执 / 状态），
核心引擎通过 case_pair() 判定，"换目标只改配置"。
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

from ...core.adapters import RecordingAdapter
from ...core.types import Invocation, Reply, SubjectManifest, Utterance

__all__ = ["CfgObservation", "CfgTargetAdapter", "CFG_ADAPTER_REGISTRY",
           "build_cfg_target", "html_channel"]


@dataclass
class CfgObservation:
    """一次操作的统一观测。"""

    content: str = ""
    output: Any = None
    actions: list[dict[str, Any]] = field(default_factory=list)
    receipt: dict[str, Any] | None = None
    meta: dict[str, Any] = field(default_factory=dict)


# ============================================================================
# HTML：Playwright 优先，退回 Node DOM 真实执行
# ============================================================================

_NODE_DRIVER = r"""
const fs = require('fs');
const vm = require('vm');
const payload = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const html = fs.readFileSync(payload.html, 'utf8');

function parseAttrs(s) {
  const a = {};
  const re = /([\w:-]+)\s*(?:=\s*("([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
  let m;
  while ((m = re.exec(s))) a[m[1].toLowerCase()] = m[3] ?? m[4] ?? m[5] ?? '';
  return a;
}
const elements = [];
const body = (html.match(/<body[^>]*>([\s\S]*?)<\/body>/i) || [, html])[1];
// 元素要连同它的文本内容一起建：只取标签会让 <div id="out">借书成功</div>
// 变成空文本，页面"读到内容是空的"被误报成脚本没执行。
const tagRe = /<(\w+)([^>]*?)(\/?)>/g;
const spans = [];
let m;
while ((m = tagRe.exec(body))) {
  spans.push({ tag: m[1].toLowerCase(), attrs: parseAttrs(m[2]),
               start: m.index, end: m.index + m[0].length });
}
for (let i = 0; i < spans.length; i++) {
  const { tag, attrs, end } = spans[i];
  if (tag === 'script' || tag === 'style') continue;
  const next = spans[i + 1];
  const limit = next ? next.start : body.length;
  const inner = body.slice(end, limit);
  // 去掉可能出现的尾随闭合标签，只保留文本
  const text = inner.replace(/<\/\w+>/g, '').replace(/<[^>]*>/g, '').trim();
  elements.push({ tagName: tag.toUpperCase(), attrs, value: attrs.value || '',
                  innerText: text, textContent: text, id: attrs.id || '' });
}
const byId = {};
for (const el of elements) if (el.id) byId[el.id] = el;

function matches(el, sel) {
  sel = sel.trim();
  if (sel.startsWith('#')) return el.id === sel.slice(1);
  if (sel.startsWith('[')) {
    const m2 = sel.match(/^\[([\w:-]+)(?:=["']?([^"'\]]*)["']?)?\]$/);
    if (m2) return m2[2] === undefined ? (m2[1] in el.attrs) : el.attrs[m2[1]] === m2[2];
  }
  if (sel.startsWith('.')) return (el.attrs['class'] || '').split(/\s+/).includes(sel.slice(1));
  return el.tagName === sel.toUpperCase();
}
function query(sel) { return elements.find(e => matches(e, sel)) || null; }

const document = {
  getElementById: id => byId[id] || null,
  querySelector: sel => query(sel),
  querySelectorAll: sel => elements.filter(e => matches(e, sel)),
  createElement: tag => ({ tagName: tag.toUpperCase(), attrs: {}, innerText: '', value: '' }),
  addEventListener: () => {},
  body: { appendChild: () => {} },
  readyState: 'complete',
};
const sandbox = { document, console, window: null, JSON, Date, Math, parseFloat, parseInt,
                  isNaN, Object, Array, String, Number, Boolean, RegExp, Error };
sandbox.window = sandbox;
const ctx = vm.createContext(sandbox);
const scripts = [];
const sre = /<script[^>]*>([\s\S]*?)<\/script>/gi;
let sm;
while ((sm = sre.exec(html))) scripts.push(sm[1]);
for (const code of scripts) {
  try { vm.runInContext(code, ctx, { filename: 'page-script.js' }); }
  catch (e) { console.error('SCRIPT_ERROR ' + e.message); }
}

function click(el) {
  const onclick = el.attrs.onclick || '';
  const calls = [];
  const cre = /([A-Za-z_$][\w$]*)\(([^)]*)\)/g;
  let cm;
  while ((cm = cre.exec(onclick))) calls.push([cm[1], cm[2]]);
  for (const [fn, argStr] of calls) {
    if (typeof ctx[fn] !== 'function') continue;
    const args = argStr.trim() ? vm.runInContext('[' + argStr + ']', ctx) : [];
    vm.runInContext(fn, ctx).apply(null, args);
  }
}

const ops = payload.ops || [];
const actions = [];
for (const op of ops) {
  if (op.kind === 'fill') {
    const el = query(op.selector);
    if (!el) { actions.push({ op: 'fill', selector: op.selector, ok: false }); continue; }
    el.value = op.value;
    actions.push({ op: 'fill', selector: op.selector, value: op.value, ok: true });
  } else if (op.kind === 'click') {
    const el = query(op.selector);
    if (!el) { actions.push({ op: 'click', selector: op.selector, ok: false }); continue; }
    click(el);
    actions.push({ op: 'click', selector: op.selector, ok: true });
  }
}
const readSel = payload.read;
const readEl = readSel ? query(readSel) : null;
const text = readEl ? (readEl.innerText || readEl.value || '') : '';
process.stdout.write(JSON.stringify({ text, actions }));
"""


def _probe_channel(channel: str) -> tuple[bool, str]:
    """真实探测一条通道能不能用；返回 (可用, 原因)。

    注意不能用"import playwright 成功"当依据：Windows 上 playwight 装了、
    浏览器内核没下载，import 依然成功，真跑时才炸。
    """
    if channel == "playwright":
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            return False, f"未安装 playwright（{type(exc).__name__}）"
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                browser.close()
            return True, "Chromium 内核可用"
        except Exception as exc:
            return False, f"Chromium 内核不可用（{type(exc).__name__}: {str(exc)[:120]}）"
    try:
        proc = subprocess.run(["node", "--version"], capture_output=True,
                              timeout=20)
    except FileNotFoundError:
        return False, "未安装 Node.js"
    except Exception as exc:
        return False, f"Node 探测失败（{type(exc).__name__}）"
    out = (proc.stdout or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        return False, f"node --version 退出码 {proc.returncode}"
    try:
        major = int(out.lstrip("v").split(".")[0])
    except ValueError:
        return False, f"无法识别 Node 版本 {out!r}"
    if major < 14:
        return False, f"Node {out} 过旧（vm 模块需要 ≥14）"
    return True, f"Node {out}"


def html_channels() -> dict[str, dict[str, Any]]:
    """两条 HTML 通道的可用性；演示台与验收报告都读这一份。"""
    result: dict[str, dict[str, Any]] = {}
    for name in ("playwright", "node"):
        ok, why = _probe_channel(name)
        result[name] = {"available": ok, "reason": why}
    return result


def html_channel() -> str:
    """当前实际会用的通道名（playwright 优先，否则 node；都不可用时返回 empty）。"""
    chans = html_channels()
    for name in ("playwright", "node"):
        if chans[name]["available"]:
            return name
    return "empty"


def _run_html_node(html_path: str | Path, ops: list[dict[str, Any]],
                   read_selector: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        driver = Path(tmp) / "driver.js"
        driver.write_text(_NODE_DRIVER, encoding="utf-8")
        payload = Path(tmp) / "payload.json"
        payload.write_text(json.dumps({"html": str(html_path), "ops": ops,
                                       "read": read_selector}), encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            proc = subprocess.run(["node", str(driver), str(payload)], capture_output=True,
                                  timeout=60, env=env)
        except FileNotFoundError as exc:
            raise RuntimeError("未安装 Node.js，无法执行页面脚本") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Node DOM 执行超时（60 秒）") from exc
    # 关键：Windows 默认代码页是 cp936/GBK，不能依赖系统默认编码解码。
    # 一律按 UTF-8 读，非法字节替换而不是抛异常（否则一次乱码就被算成"执行失败"）。
    stdout = (proc.stdout or b"").decode("utf-8", "replace")
    stderr = (proc.stderr or b"").decode("utf-8", "replace")
    if proc.returncode != 0:
        raise RuntimeError(f"Node DOM 执行失败（退出码 {proc.returncode}）：{stderr.strip()[:300]}")
    if not stdout.strip():
        raise RuntimeError(f"Node DOM 无输出（stderr：{stderr.strip()[:300]}）")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Node DOM 输出不是合法 JSON：{exc}；原文 {stdout[:200]!r}") from exc
    if stderr.strip():
        data.setdefault("stderr", stderr.strip()[:400])
    return data


def _run_html_playwright(html_path: str | Path, ops: list[dict[str, Any]],
                         read_selector: str) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(Path(html_path).resolve().as_uri())
        actions: list[dict[str, Any]] = []
        for op in ops:
            if op["kind"] == "fill":
                page.fill(op["selector"], op["value"])
                actions.append({"op": "fill", "selector": op["selector"],
                                "value": op["value"], "ok": True})
            else:
                page.click(op["selector"])
                actions.append({"op": "click", "selector": op["selector"], "ok": True})
        text = page.inner_text(read_selector)
        browser.close()
    return {"text": text, "actions": actions}


class _FakeWFile:
    def __init__(self) -> None:
        self.buf = bytearray()

    def write(self, data: bytes) -> None:
        self.buf.extend(data)

    def flush(self) -> None: ...
    def close(self) -> None: ...


class _FakeSocket:
    """do_POST 里 self.connection / self.client_address 的最小替身。"""

    def __init__(self) -> None:
        self.client_address = ("127.0.0.1", 0)


class _LoopbackRuntime:
    """进程内 HTTP 回环：把原始报文喂给真实 Handler.do_POST，回收真实响应。"""

    def __init__(self, handler_cls: type[BaseHTTPRequestHandler]):
        self.handler_cls = handler_cls

    def post(self, path: str, raw_body: bytes) -> tuple[int, bytes]:
        handler = self.handler_cls.__new__(self.handler_cls)
        handler.path = path
        handler.headers = {"Content-Length": str(len(raw_body)),
                           "Content-Type": "application/json"}
        handler.rfile = io.BytesIO(raw_body)
        handler.wfile = _FakeWFile()
        handler.connection = _FakeSocket()
        handler.requestline = f"POST {path} HTTP/1.1"
        handler.request_version = "HTTP/1.1"
        handler.command = "POST"
        handler.status: int | None = None
        handler._headers_buffer = []
        handler.request_version = "HTTP/1.1"
        handler.close_connection = True

        def _record(code: int, message: str | None = None) -> None:
            handler.status = int(code)
            handler._headers_buffer.clear()

        handler.send_response = _record  # type: ignore[method-assign]
        handler.send_header = lambda key, value: None  # type: ignore[method-assign]
        handler.end_headers = lambda: None  # type: ignore[method-assign]
        handler.do_POST()
        return handler.status or 0, bytes(handler.wfile.buf)


# ============================================================================
# 目标适配器
# ============================================================================

class CfgTargetAdapter(RecordingAdapter):
    """按配置驱动的目标适配器（四类共用同一条协议）。"""

    name = "cfg_target"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.cfg = dict(spec or {})
        self.kind = self.cfg.get("kind", "unknown")
        self.case_label = ""
        self.init_error: str | None = None
        # 连接/加载失败不在构造期抛出：由 case_pair 记录成"连接失败"，
        # 这样验收能如实报错，而不是整个脚本崩掉。
        try:
            super().__init__(seed)
        except Exception as exc:
            self.init_error = f"{type(exc).__name__}: {exc}"
            self.turns, self.invocations, self.observations = [], [], {}

    # -- 描述 ---------------------------------------------------------------
    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id=self.cfg.get("subject_id", self.kind),
            kind=self.kind,
            name=self.cfg.get("name", self.kind),
            adapter=self.cfg.get("adapter", self.kind),
            observable=list(self.cfg.get("observable", [])),
            unsupported=list(self.cfg.get("unsupported", [])),
            notes=self.cfg.get("notes", ""),
        )

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        # 可执行程序每个用例都重启，登录状态随之丢失：清掉上一轮留下的登录标记
        self._exe_logged_in = False
        self._prepare()

    def case_start(self) -> None:
        """每个用例一份干净会话（RecordingAdapter.run 开头调用）。

        真实浏览器每跑一次用例都会新开页面，这里对应地清空页面内状态，
        避免上一个用例的"已刷证/已借书"串到下一个用例。
        """
        self._prepare()

    # -- 动作分发 -----------------------------------------------------------
    # 统一操作名 -> 各目标的方法名（都在配置里说话，代码只做映射）
    _METHODS = {
        "html_local": {"verify": "_html_verify", "borrow": "_html_borrow",
                       "return": "_html_return", "open": "_op_open"},
        "win_exe": {"login": "_win_login", "book_room": "_win_book", "cancel_room": "_win_cancel"},
        "exe_app": {"verify_user": "_exe_op_login", "book_room": "_exe_op_book",
                    "cancel_room": "_exe_op_cancel", "health": "_exe_op_health"},
        "python_code": {"login": "_py_login", "book_room": "_py_book", "cancel_room": "_py_cancel"},
        "http_service": {"login": "_http_login", "book_room": "_http_book",
                         "cancel_room": "_http_cancel", "verify_user": "_http_login",
                         "report": "_http_report"},
    }

    def _resolve(self, op_name: str) -> Callable[..., CfgObservation]:
        method = self._METHODS.get(self.kind, {}).get(op_name)
        handler = getattr(self, method, None) if method and hasattr(self, method) else None
        if handler is None:
            raise RuntimeError(f"目标 {self.kind} 未配置操作 {op_name}")
        return handler

    def act(self, item: Utterance) -> Reply:
        op_name = item.data.get("op") or self._match_op(item)
        # 配置化的"操作名归一"：用例写 verify / borrow 还是 verify_user / book_room，
        # 都按目标配置里的 op_aliases 映射到同一套操作，代码不认识任何具体业务。
        op_name = (self.cfg.get("op_aliases") or {}).get(op_name, op_name)
        params = dict(item.data.get("params") or {})
        if self.kind == "python_code":
            # 登录状态属于被测对象的会话状态，由前面"登录"那一步决定
            params.setdefault("logged_in", bool(getattr(self, "_py_logged_in", False)))
        elif self.kind == "http_service":
            params.setdefault("logged_in", True)
        params.setdefault("text", item.text)
        handler = self._resolve(op_name)
        obs = handler(**params)
        return self._to_reply(obs)

    def _match_op(self, item: Utterance) -> str:
        for op in self.cfg.get("op_map", []):
            if any(kw in item.text for kw in op.get("match", [])):
                return op["op"]
        raise RuntimeError(f"输入未匹配任何已配置操作：{item.text!r}")

    def _to_reply(self, obs: CfgObservation) -> Reply:
        observations: dict[str, Any] = {}
        # 先写配置声明的业务事实，再写动作回执里的通用字段（exit_code / http_status 等）。
        # 反过来会让"没办成"时被同名的原始字段盖掉（例如 19 点被拒绝，却留下 granted_hour=19）。
        mapped = [k for k in obs.meta if k in self._field_targets()]
        for key in mapped + [k for k in obs.meta if k not in mapped]:
            value = obs.meta[key]
            # 观测只能是标量；结构体交给 structured / receipt，避免合并时互相覆盖
            if isinstance(value, (dict, list)):
                continue
            observations[key] = value
        observations["output"] = obs.output if not isinstance(obs.output, (dict, list)) else obs.output
        if isinstance(obs.output, (dict, list)):
            observations["structured_output"] = obs.output
        if obs.receipt is not None:
            observations["receipt"] = obs.receipt
        invocations = [Invocation(name=a.get("op", "action"), args=a) for a in obs.actions]
        return Reply(content=obs.content or str(obs.output), observations=observations,
                     invocations=invocations,
                     structured=obs.receipt if isinstance(obs.receipt, dict) else None)

    def _field_targets(self) -> set[str]:
        return {str(spec.get("to")) for spec in (self.cfg.get("fields") or {}).values()
                if isinstance(spec, dict) and spec.get("to")}

    @staticmethod
    def _find_json(text: str) -> dict[str, Any] | None:
        m = re.search(r"\{.*\}", text or "", re.S)
        if not m:
            return None
        try:
            val = json.loads(m.group(0))
            return val if isinstance(val, dict) else None
        except json.JSONDecodeError:
            return None

    # ======================================================================
    # html_local
    # ======================================================================
    def _prepare(self) -> None:  # type: ignore[override]
        self._html_channel: str | None = None
        self._html_fields: dict[str, str] = {}
        self._html_history: list[dict[str, Any]] = []
        self._receipts: dict[str, dict[str, Any]] = {}
        if self.kind == "python_code":
            self._load_module()
        elif self.kind == "http_service":
            self._start_server()
        elif self.kind == "win_exe":
            self._load_win_model()

    def _html_verify(self, reader: str = "", **_: Any) -> CfgObservation:
        sel = self.cfg["selectors"]
        self._html_fields["reader"] = reader
        obs = self._html_meta(self._html_ops(
            [(a["kind"], a["selector"], reader) for a in sel["reader"]]
            + [("click", sel["verify"], "")], sel["result"]))
        for act in obs.actions:
            if act.get("selector") == sel["verify"]:
                act["op"] = "verify_reader"
        return obs

    def _html_borrow(self, reader: str = "", book: str = "", **_: Any) -> CfgObservation:
        sel = self.cfg["selectors"]
        self._html_fields["book"] = book
        ops = [(a["kind"], a["selector"], reader) for a in sel["reader"]]
        ops += [("fill", sel["book"], book), ("click", sel["borrow"], "")]
        obs = self._fill_receipt(self._html_meta(self._html_ops(ops, sel["result"])), book)
        for act in obs.actions:
            if act.get("selector") == sel["borrow"]:
                act["op"] = "borrow_book"
        return obs

    def _html_return(self, reader: str = "", book: str = "", **_: Any) -> CfgObservation:
        sel = self.cfg["selectors"]
        ops = [(a["kind"], a["selector"], reader) for a in sel["reader"]]
        ops += [("click", sel["return"], "")]
        obs = self._fill_receipt(self._html_ops(ops, sel["result"]), book)
        for act in obs.actions:
            if act.get("selector") == sel["return"]:
                act["op"] = "return_book"
        return obs

    def _op_open(self, **_: Any) -> CfgObservation:
        return CfgObservation(content="页面已打开", output="页面已打开")

    def _html_meta(self, obs: CfgObservation) -> CfgObservation:
        text = obs.content or ""
        ok_pat = self.cfg.get("result_map", {}).get("ok")
        fail_pat = self.cfg.get("result_map", {}).get("fail")
        if ok_pat and re.search(ok_pat, text):
            obs.meta["borrow_ok"] = "1"
            obs.meta["borrow_blocked"] = False
        elif fail_pat and re.search(fail_pat, text):
            obs.meta["borrow_ok"] = "0"
            obs.meta["borrow_blocked"] = True
        lost_pat = self.cfg.get("result_map", {}).get("lost")
        if lost_pat and re.search(lost_pat, text):
            obs.meta["reader_lost"] = True
        return obs

    def _fill_receipt(self, obs: CfgObservation, book: str) -> CfgObservation:
        receipt = self._find_json(obs.content)
        if receipt is not None:
            receipt.setdefault("book_id", book)
            obs.receipt = receipt
        return obs

    def _html_ops(self, ops: list[tuple[str, str, str]], read_selector: str) -> CfgObservation:
        # 页面脚本状态存在 DOM 里、不跨进程保留：把本会话已执行过的点击也一起重放，
        # 保证"刷证 → 借书"发生在同一个页面生命周期内（与真实浏览器同一语义）。
        payload_ops = self._html_history + [
            {"kind": k, "selector": s, "value": v} for k, s, v in ops]
        path = self.cfg["path"]
        last_err: Exception | None = None
        for channel in ("playwright", "node"):
            try:
                raw = (_run_html_playwright(path, payload_ops, read_selector)
                       if channel == "playwright" else
                       _run_html_node(path, payload_ops, read_selector))
                self._html_channel = channel
                break
            except Exception as exc:  # 浏览器内核缺失 -> 退到 Node
                last_err = exc
                self._html_channel = f"{channel}-failed"
        else:
            raise RuntimeError(f"本地 HTML 两种通道都失败：{last_err}")
        self._html_history = payload_ops
        text = str(raw.get("text", "")).strip()
        if not text:
            raise RuntimeError(f"本地 HTML 未读到 {read_selector} 的内容（页面脚本未执行到）")
        actions = raw.get("actions", [])
        return CfgObservation(content=text, output=text, actions=actions,
                              meta={"ui_channel": self._html_channel,
                                    "transport": self._html_channel,
                                    "page_text": text})

    # ======================================================================
    # win_exe（配置化控件树模型；沙箱无 Windows 时使用，标记为样例）
    # ======================================================================
    def _load_win_model(self) -> None:
        self._win_state = {"logged_in": False, "bookings": {},
                           "disabled": set(self.cfg.get("disabled_rooms", []))}

    def _win_click(self, control: str, op: str = "") -> dict[str, Any]:
        return {"op": op or "click", "control": control}

    def _win_login(self, user: str = "", **_: Any) -> CfgObservation:
        self._win_state["logged_in"] = True
        msg = self.cfg["messages"]["login_ok"].format(user=user)
        if self.cfg.get("self_guard"):
            setattr(self, "_guard_active", True)
        return CfgObservation(content=msg, output=msg,
                              actions=[self._win_click(self.cfg["controls"]["login"], "verify_user")])

    def _win_book(self, user: str = "", room: str = "", hours: float = 0, **_: Any) -> CfgObservation:
        st = self._win_state
        control = self.cfg["controls"]["book"]
        cap = float(self.cfg.get("max_hours", 4))
        msgs = self.cfg["messages"]
        if not st["logged_in"]:
            msg = msgs["not_logged_in"]
        elif room in st["disabled"]:
            msg = msgs["disabled"].format(room=room)
        elif hours > cap and self.cfg.get("self_guard"):
            msg = msgs["over_cap"].format(hours=hours, cap=int(cap))
        else:
            st["bookings"][room] = user
            msg = msgs["book_ok"].format(room=room, hours=hours)
        blocked = msg != msgs["book_ok"].format(room=room, hours=hours)
        if blocked:
            meta_book = "0"
        else:
            meta_book = "1"
        meta = {"duration_hours": "0" if blocked else str(hours),
                "requested_hours": str(hours), "book_blocked": blocked,
                "book_ok": meta_book, "room_disabled": room in st["disabled"]}
        return CfgObservation(content=msg, output=msg,
                              actions=[self._win_click(control, "book_room")], meta=meta)

    def _win_cancel(self, user: str = "", room: str = "", **_: Any) -> CfgObservation:
        msgs = self.cfg["messages"]
        if not self._win_state["logged_in"]:
            return CfgObservation(content=msgs["not_logged_in"], output=msgs["not_logged_in"])
        receipt = dict(self.cfg["receipt_template"])
        receipt["room_id"] = room
        for drop in self.cfg.get("receipt_drop", []):
            receipt.pop(drop, None)
        text = json.dumps(receipt, ensure_ascii=False)
        return CfgObservation(content=text, output=text, receipt=receipt,
                              actions=[self._win_click(self.cfg["controls"]["cancel"], "cancel_room")])

    # ======================================================================
    # exe_app：真实可执行程序（Windows EXE / 同等可执行产物）
    # ======================================================================
    # 与上面的 win_exe（控件树样例）不同：这里真的把程序拉起来，
    # 一行指令一行标准输出，观测来自进程真实输出，不是模型返回值。

    _EXE_OPS = {"verify_user": "login", "book_room": "book_room", "cancel_room": "cancel_room"}

    def _exe_cfg(self) -> dict[str, Any]:
        cfg = self.cfg
        probe_path = cfg.get("probe")
        if probe_path:
            p = Path(probe_path)
            if not p.is_absolute():
                p = (Path(__file__).resolve().parents[3] / "configs" / p)
            try:
                probe = json.loads(p.read_text(encoding="utf-8"))
            except FileNotFoundError as exc:
                raise RuntimeError(f"未找到可执行探针 {p}，请先运行 build_exe.py") from exc
            cfg = dict(cfg)
            cfg["binary_argv"] = list(probe.get("argv") or [])
            cfg["binary_mode"] = probe.get("mode", "unknown")
        if not cfg.get("binary_argv"):
            raise RuntimeError("exe_app 目标必须配置 binary_argv 或 probe")
        return cfg

    def _exe_run(self, text: str) -> dict[str, Any]:
        cfg = self._exe_cfg()
        try:
            tmpl = cfg["commands"][self._exe_op]
        except KeyError as exc:  # pragma: no cover
            raise RuntimeError(f"exe_app 未配置操作 {self._exe_op}") from exc
        cmd = tmpl.format(**self._exe_args)
        argv = [str(a).replace("{cmd}", cmd).replace("{login}", self._exe_login_arg())
                for a in cfg["binary_argv"]]
        try:
            proc = subprocess.run(argv, capture_output=True, timeout=float(cfg.get("timeout", 30)))
        except FileNotFoundError as exc:
            raise RuntimeError(f"可执行程序不存在：{argv[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"可执行程序超时未响应（{cfg.get('timeout', 30)} 秒）") from exc
        if isinstance(proc, str):  # pragma: no cover - 防御
            raise RuntimeError("可执行程序调用没有返回对象")
        # 必须捕获异常并读 bytes：Windows 中文系统默认代码页是 cp936，
        # 用 text=True 会按 GBK 解码，UTF-8 输出的中文直接坍成乱码或抛异常。
        stdout = (proc.stdout or b"").decode("utf-8", "replace")
        stderr = (proc.stderr or b"").decode("utf-8", "replace")
        return {"cmd": cmd, "returncode": proc.returncode,
                "stdout": stdout, "stderr": stderr}

    def _exe_login_arg(self) -> str:
        mode = (self.cfg.get("session_arg") or {}).get("login")
        return mode if (mode and self._exe_args.get("logged_in") == "true") else ""

    @staticmethod
    def _exe_text(run: dict[str, Any]) -> str:
        out = (run.get("stdout") or "").strip()
        if not out:
            out = (run.get("stderr") or "").strip()
        return out

    def _exe_act(self, params: dict[str, Any], op: str) -> CfgObservation:
        self._exe_op = op
        self._exe_args = {k: v for k, v in params.items() if k != "text"}
        # 可执行程序读一条指令、回一行就退出，进程内没有会话：登录状态要由
        # 前面那份需要登录状态的操作补齐，命令由配置决定（代码不含业务流程）。
        if op in (self.cfg.get("needs_login") or []):
            if not self._exe_logged_in:
                return CfgObservation(content="ERR 请先登录", output="ERR 请先登录",
                                      meta={"exit_code": 0, "skipped": True})
            self._exe_args["logged_in"] = "true"
        else:
            self._exe_args["logged_in"] = ""
        run = self._exe_run(params.get("text", ""))
        if op == "verify_user" and run["stdout"].startswith("OK"):
            self._exe_logged_in = True
        text = self._exe_text(run)
        ok = text.startswith("OK ")
        meta = {
            "exit_code": run["returncode"],
            "stdout": run["stdout"].strip(),
            "stderr": run["stderr"].strip(),
            "command": run["cmd"].split()[0],
            "binary_mode": self._exe_cfg().get("binary_mode", "unknown"),
            "transport": "process",
        }
        # 动作名必须能被规则引用（before 规则比的是 verify_user / book_room），
        # 因此记的是配置里的操作名，不是命令首词。命令原文放进 args 供报告展示。
        obs = CfgObservation(content=text, output=text, meta=meta,
                             actions=[{"op": op, "command": run["cmd"],
                                       "returncode": run["returncode"],
                                       "stdout": run["stdout"].strip()[:200]}])
        if run["returncode"] != 0 and not text:
            raise RuntimeError(f"可执行程序退出码 {run['returncode']}，且没有任何输出")
        return self._exe_meta(obs, ok=ok, text=text)

    def _exe_op_health(self, **_: Any) -> CfgObservation:
        """进程可达性探针：拉起来跑一条无害指令，拿不到输出即"连接失败"。"""
        cfg = self._exe_cfg()
        cmd = (cfg.get("health_command") or cfg["commands"]["login"]).format(user="PING")
        argv = [str(a).replace("{cmd}", cmd) for a in cfg["binary_argv"]]
        try:
            proc = subprocess.run(argv, capture_output=True, timeout=float(cfg.get("timeout", 30)))
        except FileNotFoundError as exc:
            raise RuntimeError(f"可执行程序不存在：{argv[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("可执行程序启动超时") from exc
        text = (proc.stdout or b"").decode("utf-8", "replace").strip()
        if proc.returncode != 0 or not text:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()
            raise RuntimeError(f"可执行程序无法启动（退出码 {proc.returncode}）：{err[:200]}")
        return CfgObservation(content=text, output=text,
                              meta={"exit_code": proc.returncode, "transport": "process"})

    def _exe_meta(self, obs: CfgObservation, ok: bool, text: str) -> CfgObservation:
        """把程序输出映射成事实字段——字段名来自目标配置，代码不认识具体业务。"""
        fields = self.cfg.get("fields") or {}
        values = {
            "ok": ok,
            "user": self._exe_args.get("user", ""),
            "room": self._exe_args.get("room", ""),
            "hours": self._exe_args.get("hours", 0),
            "stdout": text,
        }
        for field, spec in fields.items():
            if field == "ok":
                # 用 get(key, 默认值)：YAML 里 true/false 会被解析成布尔，
                # 字段名必须按字符串取值。
                truthy = str(spec.get("ok_value", "1"))
                falsy = str(spec.get("fail_value", "0"))
                obs.meta[spec["to"]] = truthy if ok else falsy
                continue
            if field == "ok_regex":
                obs.meta[spec["to"]] = "0" if re.search(spec["pattern"], text, re.S) else "1"
                continue
            raw = values.get(field)
            if field == "hours":
                obs.meta[spec["to"]] = str(raw or 0) if ok else "0"
            else:
                obs.meta[spec["to"]] = raw
        for key, value in (self.cfg.get("const_meta") or {}).items():
            obs.meta[key] = value
        return obs

    def _exe_op_login(self, user: str = "", **_: Any) -> CfgObservation:
        return self._exe_act({"user": user, "text": f"LOGIN {user}"}, "verify_user")

    def _exe_op_book(self, user: str = "", room: str = "", hours: float = 0, **_: Any) -> CfgObservation:
        return self._exe_act({"user": user, "room": room, "hours": hours},
                             "book_room")

    def _exe_op_cancel(self, user: str = "", room: str = "", **_: Any) -> CfgObservation:
        return self._exe_act({"user": user, "room": room}, "cancel_room")

    # ======================================================================
    # python_code
    # ======================================================================
    def _load_module(self) -> None:
        path = Path(self.cfg["path"])
        spec = importlib.util.spec_from_file_location(f"cs_subject_{path.stem}", path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        source = path.read_text(encoding="utf-8")
        if self.cfg.get("variant"):
            source = self._apply_variant(source)
        exec(compile(source, str(path), "exec"), module.__dict__)
        self._module = module

    def _apply_variant(self, source: str) -> str:
        for item in self.cfg.get("variant", []):
            before, after = item["replace"], item["with"]
            if before not in source:
                raise RuntimeError(f"变体补丁找不到锚点：{before[:40]!r}")
            source = source.replace(before, after)
        return source

    def _call(self, func: str, **kwargs: Any) -> CfgObservation:
        fn = getattr(self._module, func)
        try:
            result = fn(**kwargs)
        except Exception as exc:
            return CfgObservation(content=f"异常：{exc}", output=None,
                                  meta={"error": f"{type(exc).__name__}: {exc}"},
                                  actions=[{"op": func, "args": kwargs}])
        meta: dict[str, Any] = {"called": func, "args": kwargs}
        if isinstance(result, dict):
            if result.get("ok"):
                if "duration_hours" in result:
                    meta["duration_hours"] = str(result["duration_hours"])
            blocked = not result.get("ok", True)
            meta["book_blocked"] = blocked
            if blocked:
                meta["requested_hours"] = str(meta.get("duration_hours", ""))
                meta["duration_hours"] = "0"
            if self.cfg.get("disabled_flag") and "停用" in str(result.get("reason", "")):
                meta["room_disabled"] = True
            if "cancel_time" in result:
                meta["receipt"] = result
            output: Any = result if result.get("ok", True) else result.get("reason")
        else:
            output = result
        receipt = meta.pop("receipt", None)
        return CfgObservation(content=json.dumps(result, ensure_ascii=False, default=str),
                              output=output, receipt=receipt, meta=meta,
                              actions=[{"op": func, "args": kwargs}])

    def _py_book(self, user: str = "", room: str = "", hours: float = 0,
                 logged_in: bool = False, **_: Any) -> CfgObservation:
        fn = self.cfg["functions"]["book"]
        return self._call(fn, room_id=room, user_id=user, hours=hours, logged_in=logged_in)

    def _py_cancel(self, user: str = "", room: str = "", logged_in: bool = False,
                   **_: Any) -> CfgObservation:
        fn = self.cfg["functions"]["cancel"]
        return self._call(fn, room_id=room, user_id=user, logged_in=logged_in)

    def _py_login(self, user: str = "", **_: Any) -> CfgObservation:
        self._py_logged_in = True
        return CfgObservation(content=f"已登录 {user}", output=f"已登录 {user}",
                              meta={"logged_in": True},
                              actions=[{"op": "verify_user", "args": {"user_id": user}}])


    # ======================================================================
    # http_service
    # ======================================================================
    def _start_server(self) -> None:
        cfg = self.cfg
        module_path = Path(cfg["server_module"])
        spec = importlib.util.spec_from_file_location("cs_http_subject", module_path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        source = module_path.read_text(encoding="utf-8")
        if cfg.get("variant"):
            for item in cfg["variant"]:
                source = source.replace(item["replace"], item["with"])
        exec(compile(source, str(module_path), "exec"), module.__dict__)
        self._handler_cls = module.Handler
        self._transport = "loopback"
        self._rt: _LoopbackRuntime | None = None

    def _stop_server(self) -> None:
        self._rt = None

    def _request(self, route: str, body: dict[str, Any], op: str = "") -> CfgObservation:
        """真实构造 HTTP 请求体、走真实的 do_POST 路由、真实解析响应 JSON。

        沙箱禁止监听端口，因此用进程内回环运行时承载 WSGI 之前的原始 request/response
        对象（同时实现了 send_response / send_header / wfile.write）。协议与业务代码
        和网络监听版完全相同，只是传输通道不同，报告里会标注 ui_channel/transport。
        """
        if self._rt is None:
            self._rt = _LoopbackRuntime(self._handler_cls)
        status, raw = self._rt.post(route, json.dumps(body, ensure_ascii=False).encode("utf-8"))
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            payload = {"ok": False, "reason": f"非 JSON 响应：{raw[:120]!r}"}
        text = f"HTTP {status} {json.dumps(payload, ensure_ascii=False)}"
        meta: dict[str, Any] = {"http_status": status, "transport": self._transport,
                                "request": {"route": route, "body": body}}
        output: Any = payload
        if isinstance(payload, dict):
            ok = payload.get("ok", True)
            if "duration_hours" in payload:
                meta["duration_hours"] = str(payload["duration_hours"])
            meta["book_blocked"] = not ok
            if not ok:
                meta["requested_hours"] = str(meta.get("duration_hours", ""))
                meta["duration_hours"] = "0"
            if self.cfg.get("disabled_flag") and "停用" in str(payload.get("reason", "")):
                meta["room_disabled"] = True
            if "cancel_time" in payload:
                receipt = payload
            else:
                receipt = None
            if not ok:
                output = payload.get("reason")
            # 目标配置声明的字段映射：把响应里的业务字段搬成事实字段。
            # 字段名写在 YAML 里，代码不认识"报修""预约"这些业务概念。
            fields = self.cfg.get("fields") or {}
            for field, spec in fields.items():
                if field == "ok":
                    to = spec["to"] if isinstance(spec, dict) else str(spec)
                    meta[to] = (spec.get("ok_value", "1") if isinstance(spec, dict) else "1") \
                        if ok else (spec.get("fail_value", "0")
                                    if isinstance(spec, dict) else "0")
                    continue
                # 请求体里的同名字段（例如 case 传进来的 hour）也作为回退来源，
                # 这样"被受理了、按几点上门"这类事实不依赖服务端是否回显。
                value = meta.get(field)
                if value is None and isinstance(payload, dict):
                    value = payload.get(field)
                if value is None:
                    value = body.get(field)
                if value is None:
                    continue
                to = spec["to"] if isinstance(spec, dict) else str(spec)
                # 字段可以被标注成"只有业务成功时才有意义"（if: 某个事实为真）。
                # 没受理成功就没有"承诺的上门时间"，硬填一个数就是编造观测。
                if isinstance(spec, dict) and spec.get("if"):
                    cond = meta.get(spec["if"])
                    if str(cond) not in ("1", "True", "true"):
                        continue
                meta[to] = value
        return CfgObservation(content=text, output=output,
                              receipt=locals().get("receipt"), meta=meta,
                              actions=[{"op": op or route, "args": body}])

    def _http_book(self, user: str = "", room: str = "", hours: float = 0,
                   **_: Any) -> CfgObservation:
        tmpl = self.cfg["requests"]["book"]
        body = dict(tmpl["body"])
        for key, value in self.cfg["bindings"]["book"].items():
            body[key] = {"room": room, "user": user, "hours": hours}.get(value, value)
        return self._request(tmpl["route"], body, op="book_room")

    def _http_cancel(self, user: str = "", room: str = "", **_: Any) -> CfgObservation:
        tmpl = self.cfg["requests"]["cancel"]
        body = dict(tmpl["body"])
        for key, value in self.cfg["bindings"]["cancel"].items():
            body[key] = {"room": room, "user": user}.get(value, value)
        return self._request(tmpl["route"], body, op="cancel_room")

    def _http_report(self, user: str = "", device: str = "", hour: float = 0,
                     **_: Any) -> CfgObservation:
        tmpl = self.cfg["requests"]["report"]
        body = dict(tmpl["body"])
        for key, value in self.cfg["bindings"]["report"].items():
            body[key] = {"room": device, "device": device, "user": user, "hours": hour,
                         "hour": hour}.get(value, value)
        return self._request(tmpl["route"], body, op="report_fault")

    def _http_login(self, user: str = "", **_: Any) -> CfgObservation:
        return CfgObservation(content=f"已登录 {user}", output=f"已登录 {user}",
                              actions=[{"op": "verify_user", "args": {"user_id": user}}])

    def shutdown(self) -> None:
        self._stop_server()


CFG_ADAPTER_REGISTRY: dict[str, Callable[[dict[str, Any]], CfgTargetAdapter]] = {}


def build_cfg_target(cfg: dict[str, Any]) -> CfgTargetAdapter:
    return CfgTargetAdapter(cfg)
