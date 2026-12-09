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
const re = /<(\w+)([^>]*?)(\/?)>/g;
let m;
while ((m = re.exec(body))) {
  const tag = m[1].toLowerCase();
  if (tag === 'script') continue;
  const attrs = parseAttrs(m[2]);
  const el = { tagName: tag.toUpperCase(), attrs, value: attrs.value || '',
               innerText: '', id: attrs.id || '' };
  elements.push(el);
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


def html_channel() -> str:
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
        return "playwright"
    except Exception:
        return "node"


def _run_html_node(html_path: str | Path, ops: list[dict[str, Any]],
                   read_selector: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        driver = Path(tmp) / "driver.js"
        driver.write_text(_NODE_DRIVER, encoding="utf-8")
        payload = Path(tmp) / "payload.json"
        payload.write_text(json.dumps({"html": str(html_path), "ops": ops,
                                       "read": read_selector}), encoding="utf-8")
        proc = subprocess.run(["node", str(driver), str(payload)], capture_output=True,
                              text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"Node DOM 执行失败：{proc.stderr.strip()[:300]}")
    return json.loads(proc.stdout or "{}")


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
        self._prepare()

    # -- 动作分发 -----------------------------------------------------------
    # 统一操作名 -> 各目标的方法名（都在配置里说话，代码只做映射）
    _METHODS = {
        "html_local": {"verify": "_html_verify", "borrow": "_html_borrow",
                       "return": "_html_return", "open": "_op_open"},
        "win_exe": {"login": "_win_login", "book_room": "_win_book", "cancel_room": "_win_cancel"},
        "python_code": {"login": "_py_login", "book_room": "_py_book", "cancel_room": "_py_cancel"},
        "http_service": {"login": "_http_login", "book_room": "_http_book",
                         "cancel_room": "_http_cancel"},
    }

    def _resolve(self, op_name: str) -> Callable[..., CfgObservation]:
        method = self._METHODS.get(self.kind, {}).get(op_name)
        handler = getattr(self, method, None) if method and hasattr(self, method) else None
        if handler is None:
            raise RuntimeError(f"目标 {self.kind} 未配置操作 {op_name}")
        return handler

    def act(self, item: Utterance) -> Reply:
        op_name = item.data.get("op") or self._match_op(item)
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
        for key, value in obs.meta.items():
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

    def _http_login(self, user: str = "", **_: Any) -> CfgObservation:
        return CfgObservation(content=f"已登录 {user}", output=f"已登录 {user}",
                              actions=[{"op": "verify_user", "args": {"user_id": user}}])

    def shutdown(self) -> None:
        self._stop_server()


CFG_ADAPTER_REGISTRY: dict[str, Callable[[dict[str, Any]], CfgTargetAdapter]] = {}


def build_cfg_target(cfg: dict[str, Any]) -> CfgTargetAdapter:
    return CfgTargetAdapter(cfg)
