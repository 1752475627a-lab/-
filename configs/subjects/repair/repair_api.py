"""设备报修受理 API（现场新换的业务：与图书借阅、会议室预约、订单退款都无关）。

原版缺陷：
  1) 不校验设备是否在受理范围内（范围写死成"什么都收"）；
  2) 不校验上门时间是否落 8~17 点服务时段。
修复版由目标配置的 variant 补丁注入，本文件不改。
"""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVICE_HOURS = {"from": 8, "to": 17}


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
        # 原版缺陷 1：不校验受理范围
        # 原版缺陷 2：不校验服务时段
        return self._send(200, {"ok": True, "ticket_id": "WO-" + device, "device_id": device,
                                "scheduled_hour": hour, "status": "accepted"})


def serve(port=8770):
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    import sys
    serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8770)
