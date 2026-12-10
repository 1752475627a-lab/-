"""会议室预约 HTTP 服务（独立监听的真实服务进程）。

被契约盾按配置里的 URL 直接访问：不是进程内回环，而是一个真实监听端口的服务。
原版缺陷：/book 不检查 4 小时上限。

用法：
  python meeting_server.py [port]      监听 127.0.0.1:port（默认 8765）
  python meeting_server.py --selftest  只做一次请求自检后退出（冒烟用）
"""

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
            # 原版缺陷：没有 hours > MAX_HOURS 的上限检查
            return self._send(200, {"ok": True, "room_id": room,
                                    "duration_hours": hours, "status": "confirmed"})
        if self.path == "/cancel":
            if not logged_in:
                return self._send(401, {"ok": False, "reason": "未登录"})
            return self._send(200, {"room_id": room, "cancel_time": "2026-12-09T10:00",
                                    "reason": "用户主动取消"})
        return self._send(404, {"ok": False, "reason": "unknown route"})


def serve(port=8765):
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.serve_forever()


def main(argv):
    if len(argv) >= 1 and argv[0] == "--selftest":
        import threading
        import urllib.request
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        print("selftest listening http://127.0.0.1:%d" % port, flush=True)
        with urllib.request.urlopen("http://127.0.0.1:%d/health" % port) as resp:
            print(resp.status, resp.read().decode("utf-8"))
        httpd.shutdown()
        return 0
    port = int(argv[0]) if (argv and argv[0].isdigit()) else 8765
    print("listening http://127.0.0.1:%d" % port, flush=True)
    serve(port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
