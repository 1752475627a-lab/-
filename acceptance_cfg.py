"""v0.5.2 验收：配置驱动的真实接入 + 严格验收判定。

四个包外目标（本地 HTML / Windows EXE / 独立 Python 文件 / HTTP 服务）×
两个非退款业务（图书借阅 / 会议室预约），每个目标：
  - 一条正常用例：原版与修复版都必须真正办成，且每条检查项都被真正判定过；
  - 一条指定违规用例：原版必须在**指定规则**上命中违规，修复版在同一规则上通过。
未执行到目标规则、连接失败、原版意外通过、正常用例没真正办成 —— 任一出现，
该目标判失败，整体验收 FAIL（退出码 1）。

操作 / 控件 / 函数 / 请求 / 规则全部来自 configs/ 下的 YAML，核心引擎不改。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from contract_shield import __version__
from contract_shield.adapters.cfg import (adapter_for, load_business, load_facts,
                                         load_rules, load_suite, load_target)
from contract_shield.adapters.cfg.targets import html_channels
from contract_shield.core.platform import Platform

CORE_FILES = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "contract_shield" / "core").glob("*.py"))

# ---- 目标清单：换目标只改配置（kind + 配置路径 + 业务） ----
# 业务的事实提取、规则、用例都写在 configs/businesses/*.yaml 里，这里不写死任何业务。
TARGETS = [
    {"label": "本地 HTML：社区图书馆自助借还", "business": "library",
     "before": "library_html", "after": "library_html_fixed"},
    {"label": "真实可执行程序：会议室预约客户端（Windows EXE 产物）", "business": "room",
     "before": "meeting_exe", "after": "meeting_exe_fixed"},
    {"label": "独立 HTTP 地址：会议室预约服务", "business": "room",
     "before": "meeting_url", "after": "meeting_url_fixed"},
    {"label": "独立 Python 文件：会议室预约模块", "business": "room",
     "before": "room_py", "after": "room_py_fixed"},
    {"label": "现场新业务：设备报修受理 API（此前未内置）", "business": "repair",
     "before": "repair_api", "after": "repair_api_fixed"},
]


def core_fingerprint() -> str:
    digest = hashlib.sha256()
    for rel in CORE_FILES:
        digest.update((ROOT / rel).read_bytes())
    return digest.hexdigest()[:16]


def _force_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _fmt_obs(snapshot: dict[str, Any]) -> str:
    obs = snapshot.get("observations") or {}
    parts = []
    for key in ("output", "receipt", "http_status", "duration_hours",
                "transport", "ui_channel", "binary_mode"):
        if key in obs and obs[key] is not None:
            val = obs[key]
            if not isinstance(val, str):
                val = json.dumps(val, ensure_ascii=False)
            parts.append(f"{key}={val[:80]}")
    return "；".join(parts) or "（无观测）"


def _rule_line(rule_id: str, snap: dict[str, Any]) -> str:
    info = (snap.get("rules") or {}).get(rule_id) or {}
    status = info.get("status", "missing")
    label = {"violated": "命中违规", "ok": "通过", "undetermined": "未判定",
             "missing": "未执行"}.get(status, status)
    return f"{rule_id}={label}：{info.get('message', '')}"


def run_target(target: dict[str, Any], platform: Platform) -> dict[str, Any]:
    business = load_business(f"businesses/{target['business']}.yaml")
    rules = load_rules(business.rule_refs)
    platform.facts = load_facts(business.facts) or (lambda rec: dict(rec.observations))
    normal = load_suite(business.normal_refs, "normal")
    violation = load_suite(business.violation_refs, "violation")
    cfg_b, cfg_a = load_target(target["before"]), load_target(target["after"])
    tested = bool(cfg_b.get("tested")) and bool(cfg_a.get("tested"))

    result: dict[str, Any] = {"label": target["label"], "business": business.business_id,
                              "kind": cfg_b.get("kind"), "tested": tested,
                              "sample": bool(cfg_b.get("sample")),
                              "normal": [], "violation": [], "ok": True}

    for case in normal.cases[:1]:
        base, subj = adapter_for(cfg_b), adapter_for(cfg_a)
        pair = platform.case_pair(base, subj, case, rules)
        result["normal"].append(pair)
        if not pair.ok:
            result["ok"] = False
        _shutdown(base); _shutdown(subj)

    for case in violation.cases[:1]:
        base, subj = adapter_for(cfg_b), adapter_for(cfg_a)
        pair = platform.case_pair(base, subj, case, rules)
        result["violation"].append(pair)
        if not pair.ok:
            result["ok"] = False
        _shutdown(base); _shutdown(subj)

    return result


def _shutdown(adapter: Any) -> None:
    for name in ("shutdown", "_stop_server"):
        fn = getattr(adapter, name, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


def print_target(result: dict[str, Any]) -> None:
    tag = "[实测]" if result["tested"] else "[样例]"
    print(f"\n{'=' * 70}")
    print(f"{tag} {result['label']}（kind={result['kind']}，业务={result['business']}）")

    for pair in result["normal"]:
        print(f"\n  [正常用例] {pair.case_id}  判定：{'PASS' if pair.ok else 'FAIL'}")
        print(f"    实际操作：{' → '.join(pair.detail.get('script', []))}")
        print(f"    原版观测：{_fmt_obs(pair.before)}")
        print(f"    修复版观测：{_fmt_obs(pair.after)}")
        for rid in pair.detail.get("rules", []):
            print(f"      原版 {_rule_line(rid, pair.before)}")
            print(f"      修复版 {_rule_line(rid, pair.after)}")
        for err in pair.errors:
            print(f"    ✗ {err}")

    for pair in result["violation"]:
        expect = pair.detail.get("expect_rules", [])
        print(f"\n  [违规用例] {pair.case_id}  指定规则：{', '.join(expect)}"
              f"  判定：{'PASS' if pair.ok else 'FAIL'}")
        print(f"    实际操作：{' → '.join(pair.detail.get('script', []))}")
        print(f"    预期：原版在 {', '.join(expect)} 上命中，修复版通过")
        print(f"    原版观测：{_fmt_obs(pair.before)}")
        print(f"    修复版观测：{_fmt_obs(pair.after)}")
        for rid in expect:
            print(f"      原版 {_rule_line(rid, pair.before)}")
            print(f"      修复版 {_rule_line(rid, pair.after)}")
        for err in pair.errors:
            print(f"    ✗ {err}")


def main() -> int:
    _force_utf8_stdio()
    print(f"=== 契约盾通用测试平台 v{__version__} · 配置驱动真实接入 ===")
    fingerprint = core_fingerprint()
    print(f"核心引擎指纹（core/*.py）：{fingerprint}")

    platform = Platform()
    results = [run_target(t, platform) for t in TARGETS]
    for r in results:
        print_target(r)

    fingerprint_after = core_fingerprint()
    print(f"\n{'=' * 70}")
    print("--- 能力声明 ---")
    print("  已实测（本轮真实运行）：")
    for r in results:
        if r["tested"]:
            print(f"    - {r['kind']}：{r['label']}")
    print("  样例（协议验证通过，需真实环境）：")
    for r in results:
        if not r["tested"]:
            print(f"    - {r['kind']}：{r['label']}")
    print("  预留扩展（只有适配器接口，不宣称支持）：mobile / Java / Go / database / performance / security")
    print(f"  核心引擎指纹前后一致（新增目标不改核心）：{fingerprint == fingerprint_after}")

    ok = all(r["ok"] for r in results) and fingerprint == fingerprint_after
    print("\n--- 总体判定 ---")
    for r in results:
        print(f"  {'PASS' if r['ok'] else 'FAIL'}  {r['kind']:<14} {r['label']}")
    print(f"平台验收：{'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
