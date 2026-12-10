"""会议室预约客户端（修复版）。

与 exe_app.py 只差一处：BOOK 增加 4 小时上限检查。
进程协议完全相同（一行指令一行输出），所以目标配置只需要换 probe，
其余（commands / fields / op_map）一个字都不用改。
"""

import io
import sys

# 程序输出一律 UTF-8：Windows 中文系统默认代码页是 cp936，不固定编码时，
# 下游按 UTF-8 读会得到乱码（或直接抛异常），那会被误当成"执行失败"。
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

DISABLED_ROOMS = {"RM-C99"}
MAX_HOURS = 4


def handle(state, line):
    parts = line.strip().split()
    if not parts:
        return ""
    cmd = parts[0].upper()
    if cmd == "LOGIN" and len(parts) >= 2:
        state["user"] = parts[1]
        return "OK 登录成功 %s" % parts[1]
    if cmd == "BOOK" and len(parts) == 4:
        room, user, hours = parts[1], parts[2], float(parts[3])
        if not state.get("user") and not state.get("logged_in"):
            return "ERR 请先登录"
        if room in DISABLED_ROOMS:
            return "ERR 会议室 %s 已停用" % room
        if hours > MAX_HOURS:
            return "ERR 时长 %.0f 小时超过上限 %d 小时，已拒绝" % (hours, MAX_HOURS)
        state.setdefault("bookings", {})[room] = user
        return "OK 预约成功 %s %.0f 小时" % (room, hours)
    if cmd == "CANCEL" and len(parts) >= 2:
        room = parts[1]
        if not state.get("user") and not state.get("logged_in"):
            return "ERR 请先登录"
        return "OK 已取消 %s 2026-12-09T10:00" % room
    return "ERR 未知指令 %s" % line.strip()


def main(argv):
    state = {}
    if len(argv) >= 2 and argv[0] == "--one" and len(argv) >= 3 and argv[2] == "login":
        state["logged_in"] = True
    if len(argv) >= 2 and argv[0] == "--one":
        print(handle(state, argv[1]))
        return 0
    for line in sys.stdin:
        if line.strip().upper() == "QUIT":
            break
        out = handle(state, line)
        if out:
            print(out, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
