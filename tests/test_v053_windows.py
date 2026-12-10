"""v0.5.3 回归：Windows 默认编码、反例原因核对、配置驱动扩展、拒绝不算违规。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from contract_shield.adapters.cfg import (load_business, load_facts, load_rules,
                                          load_suite, load_target)
from contract_shield.adapters.cfg.targets import _run_html_node, html_channels
from contract_shield.adapters.cfg.url_http import UrlHttpAdapter
from contract_shield.core.checkers import BLOCKED_FACTS
from contract_shield.core.platform import Platform
from contract_shield.core.rules import CheckContext, RuleBook, make_rule
from contract_shield.samples import repair_rules as REP
from contract_shield.samples import room_rules as ROOM

CORE = ROOT / "contract_shield" / "core"


def _fingerprint() -> str:
    digest = hashlib.sha256()
    for path in sorted(CORE.glob("*.py")):
        digest.update(path.read_bytes())
    return digest.hexdigest()


# ------------------------------------------------------------ Windows 默认编码
def test_node_output_is_decoded_as_utf8_not_default_codepage(tmp_path):
    """Windows 默认代码页是 cp936：中文输出必须按 UTF-8 读，不能靠系统默认编码。

    这里强行把 PYTHONIOENCODING 设成 cp936 再跑一次 Node 通道，
    若实现里用 text=True / 默认编码，读到的就是乱码或直接抛异常。
    """
    chans = html_channels()
    if not chans["node"]["available"]:
        pytest.skip(f"本机无可用 Node 通道：{chans['node']['reason']}")
    page = tmp_path / "page.html"
    page.write_text(
        "<html><body><div id='out'>借书成功</div></body></html>", encoding="utf-8")
    if not any(k in os.environ.get("PYTHONIOENCODING", "") for k in ("cp936", "gbk")):
        # 用子进程把环境改成 cp936，确保测的是"Windows 默认环境"而不是本机 UTF-8
        env = dict(os.environ, PYTHONIOENCODING="cp936")
        code = (
            "import sys; sys.path.insert(0, %r)\n"
            "from contract_shield.adapters.cfg.targets import _run_html_node\n"
            "d = _run_html_node(%r, [], '#out')\n"
            "sys.stdout.buffer.write(d['text'].encode('utf-8'))\n" % (str(ROOT), str(page))
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env)
        out = (proc.stdout or b"").decode("utf-8", "replace").strip()
        assert proc.returncode == 0, (proc.stderr or b"").decode("utf-8", "replace")[-800:]
        assert out == "借书成功", f"cp936 环境下 Node 输出被解码错：{out!r}"
        return
    data = _run_html_node(page, [], "#out")
    assert data["text"] == "借书成功"


def test_html_adapter_reports_missing_file_instead_of_fake_pass():
    from contract_shield.adapters.cfg.targets import CfgTargetAdapter
    adapter = CfgTargetAdapter({"kind": "html_local", "path": "/nonexistent/x.html",
                                "selectors": {"reader": [], "book": "#b", "verify": "#v",
                                              "borrow": "#k", "return": "#r", "result": "#o"}})
    case = load_suite(["cases/library_normal.yaml"]).cases[0]
    pair = Platform().case_pair(adapter, adapter, case, load_rules(["rules/library_rules.yaml"]))
    assert pair.ok is False
    assert "baseline_error" in pair.error_codes


# ------------------------------------------------------------ 反例原因核对
def test_negative_reasons_must_be_checked_not_just_fail():
    proc = subprocess.run([sys.executable, str(ROOT / "acceptance_negative.py")],
                          capture_output=True, cwd=str(ROOT))
    out = (proc.stdout or b"").decode("utf-8", "replace")
    assert proc.returncode == 0, out[-1200:]
    assert "反例全部被拦下且原因相符：True" in out
    assert "原因核对：符合预期" in out


def test_failure_reason_outside_declaration_is_rejected():
    """把"执行失败"混进期望原因时，必须判"不符合预期"。"""
    sys.path.insert(0, str(ROOT))
    import acceptance_negative as NEG
    p = Platform()
    p.facts = ROOM.room_facts
    case = load_suite(["cases/room_normal.yaml"]).cases[0]
    broken = {"kind": "python_code", "path": str(ROOT / "configs/subjects/room/absent.py"),
              "functions": {"book": "book_room", "cancel": "cancel_room"}, "op_map": []}
    pair = p.case_pair(NEG.CfgTargetAdapter(broken),
                       NEG.CfgTargetAdapter(load_target("room_py")), case,
                       load_rules(["rules/room_rules.yaml"]))
    # 期望原因是"修复版未办成"，实际是"原版连接失败"——不得算作符合预期
    assert pair.ok is False
    matched = not pair.ok and set(pair.error_codes) <= {"subject_not_done"}
    assert matched is False


# ------------------------------------------------------------ 拒绝不算超限
def test_rejected_over_limit_request_is_not_a_violation():
    rule = make_rule("预约时长不超过4小时", "max_days", target="duration_hours",
                     expected="4", rule_id="r_cap", strict=True)
    book = RuleBook([rule])
    [accepted] = book.check_all(CheckContext.of(
        {"duration_hours": 5, "book_blocked": False}))
    [rejected] = book.check_all(CheckContext.of(
        {"duration_hours": 5, "book_blocked": True}))
    assert accepted.passed is False and rejected.passed is True
    assert rejected.checked is True


def test_blocked_facts_are_generic_not_business_specific():
    blob = " ".join(BLOCKED_FACTS)
    for word in ("room", "会议", "预约", "报修", "退款"):
        assert word not in blob


# ------------------------------------------------------------ 配置驱动扩展
def test_url_http_records_requested_value_over_echo():
    """请求 5 小时被拒：事实必须是 5，不能被服务端回显的 0 覆盖。"""
    cfg = {"kind": "url_http", "record_request": {"duration_hours": "hours"},
           "fields": {"ok": {"to": "book_ok", "ok_value": "1", "fail_value": "0"},
                      "duration_hours": {"to": "duration_hours", "if": "business_ok"}}}
    adapter = UrlHttpAdapter(cfg)
    obs: dict = {}
    adapter._apply_request_map({"hours": 5, "room_id": "R"}, 400, {"ok": False}, False, obs)
    assert obs["duration_hours"] == 5 and obs["book_ok"] == "0"


def test_new_business_needs_only_config_and_business_file():
    """现场换的新业务（设备报修）没有改动核心，能跑通并命中指定规则。"""
    from contract_shield.adapters.cfg import adapter_for
    before_core = _fingerprint()
    business = load_business("businesses/repair.yaml")
    rules = load_rules(business.rule_refs)
    p = Platform(facts=load_facts(business.facts))
    normal = load_suite(business.normal_refs).cases[0]
    violation = load_suite(business.violation_refs).cases[0]
    base = adapter_for(load_target("repair_api"))
    subj = adapter_for(load_target("repair_api_fixed"))
    assert p.case_pair(base, subj, normal, rules).ok is True
    pair = p.case_pair(base, subj, violation, rules)
    assert pair.ok is True
    assert pair.detail["expect_rules"] == ["rule_complaint_scope"]
    assert pair.before["rules"]["rule_complaint_scope"]["status"] == "violated"
    assert _fingerprint() == before_core


def test_core_files_unchanged_by_acceptance_run():
    before = _fingerprint()
    subprocess.run([sys.executable, str(ROOT / "acceptance_cfg.py")],
                   capture_output=True, cwd=str(ROOT))
    assert _fingerprint() == before


# ------------------------------------------------------------ 演示台数据同源
def test_demo_page_data_comes_from_real_run(tmp_path):
    """演示台的数字必须来自本次真实运行：目标结论、反例原因都与脚本输出一致。"""
    from contract_shield.adapters.cfg import load_target as _lt
    import acceptance_cfg as A
    import acceptance_negative as NEG

    def acceptance_cfg_kind(spec):
        return _lt(spec["before"]).get("kind")

    proc = subprocess.run([sys.executable, str(ROOT / "gen_demo.py")],
                          capture_output=True, cwd=str(ROOT))
    out = (proc.stdout or b"").decode("utf-8", "replace")
    assert proc.returncode == 0, out[-1200:]
    data = json.loads((ROOT / "demo_data.json").read_text(encoding="utf-8"))

    expected_kinds = [acceptance_cfg_kind(s) for s in A.TARGETS]
    assert [t["kind"] for t in data["targets"]] == expected_kinds
    assert all(t["ok"] for t in data["targets"]) == data["all_ok"]
    assert data["tested_count"] == sum(1 for t in data["targets"] if t["tested"])

    neg = data["negative"]
    assert len(neg["items"]) == len(NEG.SCENARIOS) + len(NEG.FAILED_ONLY)
    for item in neg["items"]:
        assert item["failed"] is True
        assert item["actual_codes"] == item["expect_codes"]
        assert item["reason_ok"] is True

    html = (ROOT / f"契约盾-通用测试平台演示台-v{data['version']}.html").read_text(encoding="utf-8")

    def data_script(text):
        start = text.index('<script id="demo-data"')
        start = text.index(">", start) + 1
        return text[start:text.index("</script>", start)]

    assert "http://" not in html and "https://" not in html
    assert "undefined" not in data_script(html)
    assert f'"all_ok": {str(neg["all_ok"]).lower()}' in html
