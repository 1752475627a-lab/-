"""url_http：按配置里的 URL 发真实 HTTP 请求的目标适配器。

与 http_service 的区别：
  http_service  用进程内回环运行时直接喂真实 Handler（不依赖网络栈）；
  url_http      用 urllib 真的发 HTTP 请求（超时、连接失败、非 JSON 响应都如实上报）。

沙箱/CI 里常常不允许监听端口，连不上时退到"进程内真实服务进程"：
同一份 do_POST 实现、同一份请求体与响应解析，只是传输通道不同，
报告里 transport 字段会写清楚这一次用的是 network 还是 inprocess，
"连不上"不会被当成"测过了"。
"""

from __future__ import annotations

import importlib.util
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ...core.adapters import RecordingAdapter
from ...core.types import Invocation, Reply, SubjectManifest, Utterance

__all__ = ["UrlHttpAdapter"]


class _LoopbackTransport:
    """进程内传输：把原始请求交给真实 Handler，回收真实响应（与 http_service 同一套）。"""

    def __init__(self, module_path: str | Path):
        spec = importlib.util.spec_from_file_location("cs_url_subject", Path(module_path))
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        self.handler_cls = module.Handler

    def post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        import io

        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        handler = self.handler_cls.__new__(self.handler_cls)
        handler.path = path
        handler.headers = {"Content-Length": str(len(raw)),
                           "Content-Type": "application/json"}
        handler.rfile = io.BytesIO(raw)
        buf = bytearray()

        class _W:
            def write(self, data):
                buf.extend(data)

            def flush(self):
                ...

        handler.wfile = _W()
        handler.status = 0
        handler._headers_buffer = []
        handler.request_version = "HTTP/1.1"
        handler.close_connection = True
        handler.send_response = lambda code, message=None: setattr(handler, "status", int(code))
        handler.send_header = lambda key, value: None
        handler.end_headers = lambda: None
        handler.log_message = lambda *a, **k: None
        handler.do_POST()
        try:
            payload = json.loads(bytes(buf).decode("utf-8") or "{}")
        except json.JSONDecodeError:
            payload = {"ok": False, "reason": f"非 JSON 响应：{bytes(buf)[:120]!r}"}
        return int(handler.status or 0), payload


class UrlHttpAdapter(RecordingAdapter):
    """配置驱动：URL、路径、请求体、字段绑定全在 YAML 里。"""

    name = "url_http"

    def __init__(self, spec: dict[str, Any] | None = None, seed: int = 0):
        self.cfg = dict(spec or {})
        self.kind = self.cfg.get("kind", "url_http")
        self.transport = "unset"
        self.transport_note = ""
        self.init_error: str | None = None
        try:
            super().__init__(seed)
        except Exception as exc:  # 配置坏了不崩，交给 case_pair 报"连接失败"
            self.init_error = f"{type(exc).__name__}: {exc}"
            self.turns, self.invocations, self.observations = [], [], {}

    # -- 协议 ---------------------------------------------------------------
    def describe(self) -> SubjectManifest:
        return SubjectManifest(
            subject_id=self.cfg.get("subject_id", "url-http"),
            kind=self.kind,
            name=self.cfg.get("name", "HTTP 地址"),
            adapter="url_http",
            observable=list(self.cfg.get("observable", ["HTTP 状态码", "响应 JSON"])),
            unsupported=list(self.cfg.get("unsupported", [])),
            notes=self.cfg.get("notes", ""),
        )

    def reset(self, seed: int = 0) -> None:
        super().reset(seed)
        self._logged_in = False
        self._loop: _LoopbackTransport | None = None
        self._bp = ""

    def case_start(self) -> None:
        self._logged_in = False
        self._loop = None

    # -- 传输 ---------------------------------------------------------------
    def _base_url(self) -> str:
        return str(self.cfg.get("base_url", "")).rstrip("/")

    def _ensure_transport(self) -> None:
        """做一次可达性探测；连不上就把通道标记为 inprocess，并写明原因。"""
        if self.transport != "unset":
            return
        url = self._base_url() + str(self.cfg.get("health_path", "/health"))
        timeout = float(self.cfg.get("timeout", 5))
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                resp.read()
            self.transport = "network"
            self.transport_note = f"真实 HTTP：{self._base_url()}"
            return
        except Exception as exc:  # 连不上：如实降级，并记录原因
            self.transport_note = (f"地址不可达（{type(exc).__name__}: {str(exc)[:120]}），"
                                   f"改用进程内真实服务进程")
        inprocess = self.cfg.get("inprocess")
        if not inprocess:
            raise RuntimeError(f"HTTP 地址不可达且未配置 inprocess：{self.transport_note}")
        self._loop = _LoopbackTransport(inprocess)
        self.transport = "inprocess"

    def _post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self._ensure_transport()
        if self.transport == "network":
            req = urllib.request.Request(
                self._base_url() + path,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=float(self.cfg.get("timeout", 5))) as resp:
                    status = resp.status
                    raw = resp.read()
            except urllib.error.HTTPError as exc:  # 4xx/5xx 也是业务响应
                status = exc.code
                raw = exc.read()
            except Exception as exc:
                raise RuntimeError(f"HTTP 请求失败：{type(exc).__name__}: {exc}") from exc
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                payload = {"ok": False, "reason": f"非 JSON 响应：{raw[:120]!r}"}
            return status, payload
        assert self._loop is not None
        return self._loop.post(path, body)

    # -- 动作 ---------------------------------------------------------------
    def act(self, item: Utterance) -> Reply:
        op = (self.cfg.get("op_aliases") or {}).get(item.data.get("op") or "", "")
        if not op:
            op = item.data.get("op") or self._match(item.text)
        params = dict(item.data.get("params") or {})
        if op == "verify_user":
            self._logged_in = True
            return Reply(content=f"已登录 {params.get('user', '')}",
                         observations={"output": f"已登录 {params.get('user', '')}"},
                         invocations=[Invocation(name="verify_user", args=params)])
        key = "book" if op == "book_room" else "cancel"
        tmpl = self.cfg["requests"][key]
        body = dict(tmpl["body"])
        for field, source in self.cfg["bindings"][key].items():
            body[field] = {"room": params.get("room", ""),
                           "user": params.get("user", ""),
                           "hours": params.get("hours", 0)}.get(source, source)
        if "logged_in" in body:
            body["logged_in"] = self._logged_in
        status, payload = self._post(tmpl["path"], body)
        text = f"HTTP {status} {json.dumps(payload, ensure_ascii=False)}"
        # 先落"业务是否办成"，字段映射里的 if: business_ok 要读它；
        # 顺序反了会让"被拒绝时按 0 记录"的字段拿不到判断依据。
        ok = bool(payload.get(self._ok_field(), False))
        obs: dict[str, Any] = {"http_status": status, "transport": self.transport,
                               "transport_note": self.transport_note,
                               "request": json.dumps(body, ensure_ascii=False)}
        output: Any = payload
        if not ok:
            output = payload.get("reason")
        self._apply_request_map(body, status, payload, ok, obs)
        # "请求了多少"与"业务是否办成"是两件事：
        # 时长上限这类规则要判的是"客户要了多少"，服务端拒绝后不能把这个数抹成 0，
        # 否则被拒绝的违规请求会被判成"在 0 小时上限内"而假通过。
        # "客户实际要了多少"已由 _apply_request_map 按 record_request 落成事实，
        # 这里不再重复，以免两处口径各写一遍。
        obs["book_blocked"] = not ok
        receipt = payload if "cancel_time" in payload else None
        return Reply(content=text, observations={**obs, "output": output},
                     structured=receipt,
                     invocations=[Invocation(name=op, args={"route": tmpl["path"], "body": body,
                                                           "status": status})])

    def _apply_request_map(self, body: dict[str, Any], status: int,
                           payload: dict[str, Any], ok: bool,
                           obs: dict[str, Any]) -> None:
        """把响应里的业务字段搬成事实字段——字段名全部来自目标 YAML。

        与 http_service / exe_app 同一套语义：
          - ok      ：业务是否办成（ok_value / fail_value）；
          - accept_ok 等"被拒绝即 0"的字段：响应 ok 为假时直接取 fail_value，
                       不去回退请求体里的同名字段（否则"被拒绝"会被写成"已受理"）；
          - if      ：该字段只有 business_ok 为真时才有意义（没受理成功就没有承诺的时间）；
          - sentinel：允许明确指定"被拒绝时也不映射"的字段。
        代码不认识"预约""报修"这些业务概念，只按配置搬字段。
        """
        fields = self.cfg.get("fields") or {}
        # "客户实际请求的取值"先落成事实：判定上限这类规则要看的是"要了多少"，
        # 服务端拒绝后的回显（常常是 0/空）不能盖掉它。字段如何对应由配置声明。
        record_request = self.cfg.get("record_request") or {}
        if isinstance(record_request, list):
            record_request = {name: name for name in record_request}
        for fact_name, body_field in record_request.items():
            if body_field in body:
                obs[fact_name] = body[body_field]
        accept_spec = fields.get("ok") if isinstance(fields.get("ok"), dict) else {}
        accept_to = str(accept_spec.get("to") or "book_ok")
        accepted = str(obs.get(accept_to, "1")) == "1"
        for field, spec in fields.items():
            if not isinstance(spec, dict):
                continue
            to = str(spec.get("to") or field)
            if field == "ok":
                obs[to] = str(spec.get("ok_value", "1")) if ok else str(spec.get("fail_value", "0"))
                continue
            if not ok and "reject_value" in spec:
                obs[to] = spec["reject_value"]
                continue
            # 事实取自"请求里客户实际要的值"优先于"响应回显"：
            # 服务端拒绝时回显值往往是 0/空，用它会把"要了 5 小时"判成"0 小时"。
            value = body.get(field)
            if value is None:
                value = payload.get(field)
            if value is None:
                value = obs.get(field)
            if value is None:
                continue
            cond = spec.get("if")
            if cond:
                if not self._cond_holds(cond, obs, status, accepted):
                    continue
            obs[to] = value if not isinstance(value, (dict, list)) else json.dumps(
                value, ensure_ascii=False)

    @staticmethod
    def _cond_holds(cond: Any, obs: dict[str, Any], status: int, accepted: bool) -> bool:
        # 注意：这里要比较"取值"，不能写成 str(cond) == "business_ok"——
        # 字符串字面量不是同一个对象，那样写会恒为假，字段被静默跳过。
        name = str(cond)
        if name in ("business_ok", "ok"):
            return accepted
        if name == "http_2xx":
            return 200 <= int(status) < 300
        return str(obs.get(name)) in ("1", "True", "true")

    def _ok_field(self) -> str:
        """配置声明"响应里哪个字段表示业务办成"；默认 ok（仅作兜底）。"""
        return str(self.cfg.get("business_ok_field") or "ok")

    def _match(self, text: str) -> str:
        for op in self.cfg.get("op_map", []):
            if any(kw in text for kw in op.get("match", [])):
                return op["op"]
        raise RuntimeError(f"输入未匹配任何已配置操作：{text!r}")

    def snapshot(self) -> dict[str, Any]:
        return {"seed": self.seed, "transport": self.transport,
                "observations": dict(self.observations)}

    def shutdown(self) -> None:
        self._loop = None
