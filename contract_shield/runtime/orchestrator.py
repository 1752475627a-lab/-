"""编排器：状态机 + 节点注册 + 事件流（M0 骨架）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..llm.gateway import Gateway
from ..schemas import Rule, RunState, Stage

__all__ = ["Orchestrator", "Session", "TRANSITIONS"]

TRANSITIONS: dict[Stage, set[Stage]] = {
    Stage.BUILD: {Stage.ATTACK},
    Stage.ATTACK: {Stage.VERDICT},
    Stage.VERDICT: {Stage.REPAIR},
    Stage.REPAIR: {Stage.REGRESS},
    Stage.REGRESS: {Stage.ATTACK, Stage.PACKAGE},
    Stage.PACKAGE: set(),
}


@dataclass
class Session:
    state: RunState
    gateway: Gateway
    extras: dict[str, Any] = field(default_factory=dict)


class Orchestrator:
    """只管流程：阶段迁移、节点调用顺序、事件记录。节点本身无状态、可单测。"""

    def __init__(self, state: RunState, gateway: Gateway):
        self.session = Session(state=state, gateway=gateway)
        self.events: list[dict[str, Any]] = []

    @property
    def state(self) -> RunState:
        return self.session.state

    def goto(self, stage: Stage) -> None:
        allowed = TRANSITIONS[self.state.stage]
        if stage not in allowed:
            raise ValueError(
                f"非法状态迁移: {self.state.stage.value} -> {stage.value}，"
                f"允许: {sorted(s.value for s in allowed)}"
            )
        self.events.append({"from": self.state.stage.value, "to": stage.value})
        self.state.stage = stage

    def run_node(self, node: Any, *args: Any, **kwargs: Any) -> Any:
        name = getattr(node, "name", type(node).__name__)
        result = node.run(self.session, *args, **kwargs)
        self.events.append({"node": name, "stage": self.state.stage.value})
        return result

    def wrap(self, fn: Callable[[Session], Any]) -> Any:
        return fn(self.session)

    def register_rules(self, rules: list[Rule]) -> None:
        for rule in rules:
            self.state.rules[rule.rule_id] = rule

    def step(self, fn: Callable[[Session], Any]) -> Any:
        result = fn(self.session)
        self.events.append({"step": getattr(fn, "__name__", "step")})
        return result
