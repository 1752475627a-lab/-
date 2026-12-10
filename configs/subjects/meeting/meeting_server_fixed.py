"""会议室预约 HTTP 服务（修复版）：与 meeting_server.py 只差一处——/book 加 4 小时上限。"""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DISABLED_ROOMS = {"RM-C99"}
MAX_HOURS = 4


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

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True, "service": "meeting"})
        return self._send(404, {"ok": False, "reason": "unknown route"})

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
                return self._send(403, {"ok": False, "reason": "会议室 %s 已停用" % room})
            if hours > MAX_HOURS:
                return self._send(400, {"ok": False,
                                        "reason": "时长 %.0f 小时超过上限 %d 小时" % (hours, MAX_HOURS)})
            return self._send(200, {"ok": True, "room_id": room,
                                    "duration_hours": hours, "status": "confirmed"})
        if self.path == "/cancel":
            if not logged_in:
                return self._send(401, {"ok": False, "reason": "未登录"})
            return self._send(200, {"room_id": room, "cancel_time": "2026-12-09T10:00",
                                    "reason": "用户主动取消"})
        return self._send(404, {"ok": False, "reason": "unknown route"})
