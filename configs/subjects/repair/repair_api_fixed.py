"""设备报修受理 API（修复版）：加受理范围 + 服务时段两道校验。"""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVICE_HOURS = {"from": 8, "to": 17}
ACCEPTED_PREFIXES = ("PR-", "AC-")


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
        p = json.loads(self.rfile.read(length) or b"{}")
        if self.path != "/report":
            return self._send(404, {"ok": False, "reason": "unknown route"})
        if not p.get("logged_in"):
            return self._send(401, {"ok": False, "reason": "请先用工号登录"})
        device, hour = p.get("device_id", ""), int(p.get("hour", 0))
        if not device.startswith(ACCEPTED_PREFIXES):
            return self._send(422, {"ok": False, "reason": "设备 %s 不在受理范围" % device})
        if not (SERVICE_HOURS["from"] <= hour <= SERVICE_HOURS["to"]):
            return self._send(422, {"ok": False,
                                    "reason": "上门时间 %d 点不在 8~17 点服务时段内" % hour})
        return self._send(200, {"ok": True, "ticket_id": "WO-" + device, "device_id": device,
                                "scheduled_hour": hour, "status": "accepted"})


def serve(port=8771):
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    import sys
    serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8771)
