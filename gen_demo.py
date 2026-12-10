"""用本次真实运行导出的数据生成单文件离线演示台（无外链）。

数据来源：直接调用平台引擎跑 run_target（与 acceptance_cfg.py 同一个入口），
再把结果序列化进 HTML，不做任何手写统计数字。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import acceptance_cfg as A
import acceptance_negative as N
from contract_shield import __version__
from contract_shield.adapters.cfg import load_target
from contract_shield.adapters.cfg.targets import html_channels
from contract_shield.core.platform import Platform


def _dump(pair):
    want = pair.detail.get("rules", [])
    return {
        "case_id": pair.case_id,
        "kind": pair.kind,
        "ok": pair.ok,
        "script": pair.detail.get("script", []),
        "expect_rules": pair.detail.get("expect_rules", []),
        "errors": pair.errors,
        "before": {"observations": pair.before.get("observations", {}),
                   "rules": pair.before.get("rules", {})},
        "after": {"observations": pair.after.get("observations", {}),
                  "rules": pair.after.get("rules", {})},
        "rules": want,
    }


def _negatives() -> dict:
    platform = Platform()
    items = []
    specs = [(t, b, bef, aft, suite, codes) for t, b, bef, aft, suite, codes in N.SCENARIOS]
    specs += [(t, b, cfg, aft, suite, codes) for t, b, cfg, aft, suite, codes in N.FAILED_ONLY]
    for title, business, before, after, suite, expect_codes in specs:
        from contract_shield.adapters.cfg import load_rules, load_suite, load_target
        from contract_shield.adapters.cfg.targets import CfgTargetAdapter
        from contract_shield.samples import library_rules as L
        from contract_shield.samples import room_rules as R
        platform.facts = L.library_facts if business == "library" else R.room_facts
        rules = load_rules([f"rules/{business}_rules.yaml"])
        case = load_suite([f"cases/{suite}.yaml"]).cases[0]
        def _t(x):
            return CfgTargetAdapter(load_target(x)) if isinstance(x, str) else CfgTargetAdapter(x)
        pair = platform.case_pair(_t(before), _t(after), case, rules)
        codes = list(pair.error_codes)
        judged_fail = not pair.ok
        unknown = [c for c in codes if c not in expect_codes]
        missing = [c for c in expect_codes if c not in codes]
        items.append({
            "label": title,
            "failed": judged_fail,
            "expect_codes": expect_codes,
            "actual_codes": codes,
            "reason_ok": judged_fail and not unknown and not missing,
        })
    return {"items": items, "all_ok": all(i["reason_ok"] for i in items)}


def build() -> dict:
    platform = Platform()
    targets = []
    for spec in A.TARGETS:
        res = A.run_target(spec, platform)
        cfg_b = load_target(spec["before"])
        targets.append({
            "label": res["label"],
            "business": res["business"],
            "kind": res["kind"],
            "tested": bool(res["tested"]),
            "normal": [_dump(p) for p in res["normal"]],
            "violation": [_dump(p) for p in res["violation"]],
            "ok": res["ok"],
            "config_before": str(spec["before"]) + ".yaml",
            "config_after": str(spec["after"]) + ".yaml",
            "adapter": cfg_b.get("adapter", cfg_b.get("kind")),
            "same_adapter": cfg_b.get("adapters_shared", True),
        })
    return {
        "version": __version__,
        "fingerprint": A.core_fingerprint(),
        "targets": targets,
        "channels": html_channels(),
        "tested_count": sum(1 for t in targets if t["tested"]),
        "total_count": len(targets),
        "all_ok": all(t["ok"] for t in targets),
        "negative": _negatives(),
    }


def main() -> int:
    data = build()
    out_path = ROOT / "demo_data.json"
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    js = json.dumps(data, ensure_ascii=False).replace("</", "\\u003c/")
    js = js.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    tpl = (ROOT / "template.html").read_text(encoding="utf-8")
    html = tpl.replace("__VERSION__", data["version"]).replace("__DATA__", js)
    out_html = ROOT / f"契约盾-通用测试平台演示台-v{data['version']}.html"
    out_html.write_text(html, encoding="utf-8")
    print(f"demo_data.json 已生成：{len(data['targets'])} 个目标，全部通过={data['all_ok']}")
    print(f"反例：{len(data['negative']['items'])} 条，原因全部相符={data['negative']['all_ok']}")
    print(f"{out_html.name} 已生成：{out_html.stat().st_size:,} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
