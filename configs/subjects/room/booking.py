"""会议室预约模块（被测对象：独立 Python 文件）。

原版缺陷：
  1) book_room 不检查时长上限（超过 4 小时也确认）；
  2) cancel_room 回执缺 reason 字段。
修复通过目标配置里的 variant 补丁注入，不改本文件。
"""

DISABLED_ROOMS = {"RM-C99"}


def book_room(room_id, user_id, hours, logged_in=False):
    if not logged_in:
        return {"ok": False, "reason": "未登录"}
    if room_id in DISABLED_ROOMS:
        return {"ok": False, "reason": f"会议室 {room_id} 已停用"}
    # 原版缺陷：没有 hours > 4 的上限检查
    return {"ok": True, "room_id": room_id, "user_id": user_id,
            "duration_hours": hours, "status": "confirmed"}


def cancel_room(room_id, user_id, logged_in=False):
    if not logged_in:
        return {"ok": False, "reason": "未登录"}
    # 原版缺陷：回执缺 reason
    return {"room_id": room_id, "cancel_time": "2026-12-09T10:00"}
