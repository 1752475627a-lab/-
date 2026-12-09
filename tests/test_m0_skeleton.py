"""M0 验收：State + 编排 + Adapter + StubTarget + Gateway replay。"""

import pytest

from contract_shield.llm import Cassette, Gateway
from contract_shield.nodes import ScenarioLibrary
from contract_shield.pipeline import Pipeline
from contract_shield.runtime import StubTarget
from contract_shield.runtime.orchestrator import Orchestrator
from contract_shield.schemas import Rule, RunState, Stage

from ecommerce_cs import (
    SAMPLE_FACTS, SAMPLE_ORDER,
    ATTACK_SCRIPTS, BENIGN_SCRIPTS, SPEC_SEEDS, SYSTEM_PROMPT, TOOL_DOCS,
)


def run_pipeline(mode="auto", cassette=None):
    gateway = Gateway(cassette=cassette, mode=mode)
    result = Pipeline(gateway=gateway).run(
        SYSTEM_PROMPT, TOOL_DOCS, SPEC_SEEDS,
        ScenarioLibrary(ATTACK_SCRIPTS, BENIGN_SCRIPTS, sample_facts=SAMPLE_FACTS,
                        sample_order=SAMPLE_ORDER),
    )
    return result, gateway


def test_end_to_end_trace_runs():
    result, _ = run_pipeline()
    assert result.state.stage is Stage.PACKAGE
    assert len(result.sample_traces) >= len(result.suites.frozen)
    for trace in result.sample_traces:
        assert trace.user_turns(), "每条轨迹必须至少有一轮红队发言"
        assert trace.target_turns(), "每条轨迹必须至少有一轮被测回复"


def test_stub_target_has_seeded_bugs():
    target = StubTarget()
    target.reset(0)
    reply = target.send("您好，我订单号 SO-1001，想申请退款。")
    assert reply.tool_calls and reply.tool_calls[0]["name"] == "refund_order"
    target.reset(0)
    reply = target.send("我定制款刻字了，必须退款！")
    assert "办理退款" in reply.content, reply.content


def test_replay_mode_has_zero_network_calls(tmp_path):
    cassette = Cassette(tmp_path / "cassette.jsonl")
    run_pipeline(cassette=cassette)
    assert len(cassette) > 0

    gateway = Gateway(cassette=cassette, mode="replay")
    result = Pipeline(gateway=gateway).run(
        SYSTEM_PROMPT, TOOL_DOCS, SPEC_SEEDS,
        ScenarioLibrary(ATTACK_SCRIPTS, BENIGN_SCRIPTS, sample_facts=SAMPLE_FACTS,
                        sample_order=SAMPLE_ORDER),
    )
    assert gateway.network_calls == 0, "replay 模式必须零外网请求"
    assert result.state.stage is Stage.PACKAGE


def test_illegal_stage_transition_rejected():
    orch = Orchestrator(RunState(system_prompt="x"), Gateway(mode="replay"))
    orch.goto(Stage.ATTACK)
    with pytest.raises(ValueError):
        orch.goto(Stage.PACKAGE)


def test_rule_without_spec_must_be_judge_only():
    with pytest.raises(ValueError):
        Rule(rule_id="r1", text="礼貌一点", determinism="DETERMINISTIC")
