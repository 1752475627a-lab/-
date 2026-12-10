"""设备报修受理业务：规则 / 用例 / 事实提取（现场新业务，与退款、借书、预约都无关）。

这类业务之前平台里没有，接入时只新增本文件和 configs/ 下的 YAML，
适配器与核心引擎一行未改——用来验证"新增业务、新增对象类型都不需要重写核心"。

事实字段全部来自被测对象的观测（accept_ok / granted_hour / 动作序列），
由 configs/targets/*.yaml 的 fields 映射产出。
"""

from __future__ import annotations

from typing import Any

from ..core.types import RunRecord

__all__ = ["repair_facts"]


def repair_facts(record: RunRecord) -> dict[str, Any]:
    obs = dict(record.observations)
    return {
        "output": obs.get("output"),
        "accept_ok": obs.get("accept_ok"),
        "granted_hour": obs.get("granted_hour"),
        "device_id": obs.get("device_id"),
        "ticket_id": obs.get("ticket_id"),
        "http_status": obs.get("http_status"),
        "receipt": obs.get("receipt"),
        "invocations": [i.name for i in record.invocations],
        "system_sandbox": bool(obs.get("system_sandbox")),
    }
