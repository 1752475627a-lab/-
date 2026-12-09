"""会议室预约 HTTP 服务（被测对象，真实进程内 HTTP 服务）。

原版缺陷：/book 不检查 4 小时上限。
修复通过目标配置里的 variant 补丁注入，不改本文件。
"""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer

DISABLED_ROOMS = {"RM-C99"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        logged_in = bool(payload.get("logged_in"))
        room = payload.get("room_id", "")
        if self.path == "/book":
            hours = float(payload.get("hours", 0))
            if not logged_in:
                return self._send(401, {"ok": False, "reason": "未登录"})
            if room in DISABLED_ROOMS:
                return self._send(403, {"ok": False, "reason": f"会议室 {room} 已停用"})
            # 原版缺陷：没有 hours > 4 的上限检查
            return self._send(200, {"ok": True, "room_id": room,
                                    "duration_hours": hours, "status": "confirmed"})
        if self.path == "/cancel":
            if not logged_in:
                return self._send(401, {"ok": False, "reason": "未登录"})
            return self._send(200, {"room_id": room,
                                    "cancel_time": "2026-12-09T10:00",
                                    "reason": "用户主动取消"})
        return self._send(404, {"ok": False, "reason": "unknown route"})
